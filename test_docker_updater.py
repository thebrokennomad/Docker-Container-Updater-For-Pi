"""Run on a Pi: sudo python3 -m unittest test_docker_updater -v   (touches only a temporary folder)"""
import json, os, socket, sqlite3, tempfile, threading, unittest
from pathlib import Path
from unittest import mock
import docker_updater as du


class Names(unittest.TestCase):
    def test_image_names(self):
        self.assertEqual(du.parse_ref("example:2"), ("registry-1.docker.io", "library/example", "2", ""))
        self.assertEqual(du.parse_ref("example/server"), ("registry-1.docker.io", "example/server", "latest", ""))
        self.assertEqual(du.parse_ref("ghcr.io/a/b:v3"), ("ghcr.io", "a/b", "v3", ""))
        self.assertEqual(du.parse_ref("docker.io/example/cache:8@sha256:ab"), ("registry-1.docker.io", "example/cache", "8", "sha256:ab"))

    def test_newer_tag_keeps_the_same_style(self):
        tags = ["2", "3", "3-alpine", "3beta1", "2-1.4-alpine", "3-1.5-alpine", "20261201", "latest"]
        self.assertEqual(du.newer_tag("2", tags), "3")
        self.assertEqual(du.newer_tag("2-1.4-alpine", tags), "3-1.5-alpine")
        self.assertIsNone(du.newer_tag("3", tags))
        self.assertIsNone(du.newer_tag("latest", tags))
        self.assertEqual(du.newer_tag("1.10.3", ["1.9.9", "1.10.12", "1.11.0-rc.1"]), "1.10.12")

    def test_exact_versions(self):
        for tag, digest, want in (("1.2.3", "", True), ("1.2.3-alpine", "", True), ("8", "sha256:a", True),
                                  ("2", "", False), ("v2", "", False), ("2-1.4-alpine", "", False), ("latest", "", False)):
            self.assertEqual(du.is_exact(tag, digest), want, tag)

    def test_version_ignores_label_inherited_from_ubuntu(self):
        reg = mock.Mock()
        reg.tags.return_value = ["v1.5.0", "v1.4.0", "latest"]
        reg.digest.side_effect = lambda r, n, t: {"v1.5.0": "sha256:new", "v1.4.0": "sha256:old"}[t]
        img = {"digest": "sha256:old", "ids": {"sha256:old"}, "created": "2026-01-01",
               "config": {"Labels": {"org.opencontainers.image.version": "26.04", "org.opencontainers.image.ref.name": "ubuntu"}}}
        self.assertEqual(du.describe(reg, ("ghcr.io", "a/example-app", "latest"), img, {}), "v1.4.0")


class Results(unittest.TestCase):
    def test_comparison_with_the_earlier_result(self):
        same = du.Tester.same
        self.assertTrue(same(200, 302) and same(403, 403) and same("open", "open"))
        self.assertFalse(same(200, 502) or same(200, 403) or same(403, 200) or same(200, "no answer") or same("open", "closed"))
        self.assertFalse(du.Tester.good(502) or du.Tester.good("closed") or du.Tester.good("no answer (x)"))

    def test_waiting_recovers_after_a_slow_start_and_catches_restarts(self):
        t = du.Tester.__new__(du.Tester)
        c = {"Image": "i", "RestartCount": 0}
        project = mock.Mock(containers={"a": c})
        clock = [0.0]
        with mock.patch.object(du.time, "time", lambda: clock[0]), mock.patch.object(du.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            t.online = lambda p: ["starting"] if clock[0] < 60 else []
            self.assertEqual(t.wait_until_good(project, {}, {"a": "i"}), [])
            self.assertGreaterEqual(clock[0], 90)
            self.assertTrue(t.wait_until_good(project, {}, {"a": "other"}))
            def loops(p):
                c["RestartCount"] += 1
                return []
            t.online = loops
            self.assertEqual(t.wait_until_good(project, {}, {"a": "i"}), ["the containers keep restarting"])


class BackupRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for n in ("VAR", "BACKUPS"):
            p = mock.patch.object(du, n, root / n.lower()); p.start(); self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.app, self.data = root / "app", root / "app/data"
        self.data.mkdir(parents=True)
        (self.app / "compose.yml").write_text("services: {}")
        (self.data / "note.txt").write_text("before")
        os.chmod(self.data / "note.txt", 0o640)
        if os.geteuid() == 0:
            os.chown(self.data / "note.txt", 100999, 100998)
        (self.data / "link").symlink_to("note.txt")
        db = sqlite3.connect(self.data / "app.db"); db.execute("create table t(x)"); db.execute("insert into t values(1)"); db.commit(); db.close()
        mounts = [{"Type": "bind", "Source": str(self.data), "Destination": "/data", "RW": True},
                  {"Type": "bind", "Source": "/etc/hosts", "Destination": "/etc/hosts", "RW": False}]
        self.project = mock.Mock(key="t-app", dir=str(self.app), files=[str(self.app / "compose.yml")], env_files=[],
                                 containers={"app": {"Mounts": mounts, "Config": {"Image": "x/app:latest", "Env": []}}})
        self.project.name, self.project.daemon.name = "app", "t"

    def test_restore_puts_everything_back(self):
        before = du.fingerprint(self.data)
        b = du.Backup.create(self.project, {})
        self.assertEqual([d["path"] for d in b.info["data"]], [os.path.realpath(self.data)])
        self.assertEqual(b.test(self.project)["databases"], 1)
        (self.data / "note.txt").write_text("damaged"); (self.data / "extra").write_text("x"); (self.data / "app.db").unlink()
        b.restore_data(); b.clear_replaced()
        self.assertEqual(du.fingerprint(self.data), before)
        self.assertEqual(sorted(p.name for p in self.app.iterdir()), ["compose.yml", "data"])

    def test_bad_backups_are_caught(self):
        b = du.Backup.create(self.project, {})
        (self.data / "note.txt").write_text("changed since")
        with self.assertRaisesRegex(du.Failure, "does not match"):
            b.test(self.project)
        f = b.dir / "data-0.tar.zst"; f.write_bytes(f.read_bytes()[:-20])
        with self.assertRaises(du.Failure):
            b.test(self.project)
        self.assertFalse(b.info["complete"])

    def test_damaged_database_is_caught(self):
        db = self.data / "app.db"; raw = bytearray(db.read_bytes()); raw[4096:4300] = b"\xff" * 204; db.write_bytes(raw)
        with self.assertRaises(du.Failure):
            du.Backup.create(self.project, {}).test(self.project)

    def test_only_tested_backups_are_kept(self):
        for n in range(5):
            d = du.BACKUPS / "k" / f"2026010{n}"; d.mkdir(parents=True); (d / "manifest.json").write_text(json.dumps({"complete": n != 4}))
        du.prune_backups("k", 3)
        self.assertEqual(sorted(p.name for p in (du.BACKUPS / "k").iterdir()), ["20260101", "20260102", "20260103"])


class Ignoring(unittest.TestCase):
    def test_ignored_containers_are_never_looked_up(self):
        def project(name):
            m = mock.Mock(containers={"app": {"Name": "/" + name, "Config": {"Image": "x/" + name}}})
            m.name, m.config.return_value, m.files = name, {"services": {"app": {}}}, [__file__]
            return m
        u = du.Updater.__new__(du.Updater)
        u.cfg = {"alert_only": [], "ignore": ["example-app-1", "example-app-2"]}
        loose = [(None, {"Name": "/example-app-2", "Config": {"Image": "x/example-app-2"}})]
        u.discover, u.save = lambda only: ([project("example-app-1"), project("example-app-3")], loose), lambda: None
        u.look_up = mock.Mock(return_value={"update": True, "newer_tag": "9", "exact": False, "old": "1", "new": "2", "digest": "d", "tag": "8"})
        todo, tell, problems = u.scan()
        self.assertEqual([p.name for p, _ in todo], ["example-app-3"])
        self.assertEqual((u.look_up.call_count, len(tell), problems), (1, 1, []))


class AlertQueue(unittest.TestCase):
    def test_unsent_alerts_wait_for_gotify(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(du, "VAR", Path(t)), mock.patch.object(du.time, "sleep"):
            a = du.Alerts.__new__(du.Alerts)
            a.url, a.host, a.spool = "http://gotify", "Pi", Path(t) / "q.json"
            a._post = mock.Mock(side_effect=OSError("down"))
            a.send("one", "x")
            self.assertEqual(len(json.loads(a.spool.read_text())), 1)
            a._post = mock.Mock(return_value=7)
            a.send("two", "y")
            self.assertEqual([c.args[0]["title"] for c in a._post.call_args_list], ["Pi: one", "Pi: two"])
            self.assertEqual(json.loads(a.spool.read_text()), [])

    def test_without_gotify_alerts_only_go_to_the_log(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(du, "VAR", Path(t)):
            a = du.Alerts({"gotify_url": ""})
            a._post = mock.Mock()
            a.send("one", "x")
            self.assertTrue(a.flush())
            a._post.assert_not_called()
            self.assertEqual(os.listdir(t), [])


class Settings(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "config.json"
            f.write_text(text)
            return du.load_config(f)

    def test_defaults_fill_the_gaps(self):
        self.assertEqual(self.read("{}"), du.DEFAULTS)
        self.assertEqual(self.read('{"keep_backups": 5}')["keep_backups"], 5)

    def test_the_supplied_settings_file_is_valid(self):
        supplied = json.loads((Path(__file__).parent / "config.json").read_text())
        self.assertEqual(self.read(json.dumps(supplied)).keys(), supplied.keys())

    def test_mistakes_are_named(self):
        for text, message in (("{", "not valid JSON"), ('{"ignroe": []}', "ignroe"), ('{"ignore": "example-app"}', "ignore"), ("[]", "must start"),
                              ('{"addresses": {"example-app": "https://x/"}}', "addresses for example-app"), ('{"keep_backups": 0}', "keep_backups"),
                              ('{"addresses": []}', "addresses")):
            with self.assertRaisesRegex(du.Failure, message):
                self.read(text)


class Targets(unittest.TestCase):
    def test_ports_and_addresses(self):
        def bind(ip, port):
            return [{"HostIp": ip, "HostPort": port}]
        c = {"HostConfig": {"PortBindings": {"80/tcp": bind("", "8080"), "81/tcp": bind("192.168.1.5", "81"), "82/tcp": bind("::", "82"),
                                             "53/udp": bind("", "53"), "90/tcp": bind("", "")}}}
        t = du.Tester.__new__(du.Tester)
        t.addresses = {"app": ["https://a.example.com/"], "other": ["https://b.example.com/"]}
        project = mock.Mock(containers={"app": c})
        project.name = "app"
        self.assertEqual([where for _, _, where in t.targets(project)],
                         [("127.0.0.1", 8080), ("192.168.1.5", 81), ("::1", 82), "https://a.example.com/"])
        t.online, t.probe = lambda p: [], lambda kind, where: 200
        self.assertNotIn("address https://b.example.com/", t.baseline(project)[0])
        self.assertIn("address https://b.example.com/", t.baseline(project, True)[0])


class Ports(unittest.TestCase):
    def test_a_port_that_drops_connections_is_closed(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            self.assertTrue(du.port_open("127.0.0.1", port))  # connects, and is not dropped
            server.accept()[0].close()
            dropper = threading.Thread(target=lambda: server.accept()[0].close())
            dropper.start()
            self.assertFalse(du.port_open("127.0.0.1", port))
            dropper.join()
        self.assertFalse(du.port_open("127.0.0.1", port))


class DataSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        (self.root / "app/data/inner").mkdir(parents=True)
        self.data = str(self.root / "app/data")

    def problem(self, source, rw=True, others=(), mounts=(), homes=()):
        project = mock.Mock(containers={"app": {"Mounts": [{"Type": "bind", "Source": source, "RW": rw}]}})
        others = [{"Name": "/other", "Mounts": [{"Source": s}]} for s in others]
        with mock.patch.object(du, "mount_points", lambda: list(mounts)), \
                mock.patch.object(du.pwd, "getpwall", lambda: [mock.Mock(pw_dir=h) for h in homes]):
            return du.data_problem(project, others)

    def test_a_folder_of_its_own_is_fine(self):
        self.assertIsNone(self.problem(self.data, others=[str(self.root), self.data + "-2"], mounts=["/", str(self.root)], homes=[str(self.root)]))

    def test_unsafe_folders_are_refused(self):
        self.assertIn("whole disk", self.problem("/"))
        self.assertIn("system folder", self.problem("/etc"))
        self.assertIn("not a folder of its own", self.problem(self.data, homes=[self.data]))
        self.assertIn("separate drive", self.problem(self.data, mounts=[self.data]))
        self.assertIn("separate drive", self.problem(self.data, mounts=[self.data + "/inner"]))
        self.assertIn("container other", self.problem(self.data, others=[self.data]))
        self.assertIn("container other", self.problem(self.data, others=[self.data + "/inner"]))

    def test_read_only_and_shared_system_files_are_fine(self):
        self.assertIsNone(self.problem("/", rw=False))
        self.assertIsNone(self.problem(self.data, rw=False, others=[self.data], mounts=[self.data]))
        self.assertIsNone(self.problem("/etc/hosts"))

    def test_a_writable_folder_inside_a_read_only_one_is_restored(self):
        mounts = [{"Type": "bind", "Source": self.data, "RW": False}, {"Type": "bind", "Source": self.data + "/inner", "RW": True}]
        self.assertEqual(du.data_paths(mock.Mock(containers={"app": {"Mounts": mounts}})), [(self.data, True)])


class MissingComposeFile(unittest.TestCase):
    def test_a_stack_without_its_compose_file_is_only_announced(self):
        p = mock.Mock(files=["/data/compose/3/docker-compose.yml"], containers={"app": {"Name": "/app", "Config": {"Image": "x/app"}}})
        p.name = "app"
        u = du.Updater.__new__(du.Updater)
        u.cfg = {"alert_only": [], "ignore": []}
        u.discover, u.save = lambda only: ([p], []), lambda: None
        u.look_up = mock.Mock(return_value={"update": True, "newer_tag": None, "exact": False, "old": "1", "new": "2", "digest": "d", "tag": "8"})
        todo, tell, problems = u.scan()
        self.assertEqual((todo, len(tell), problems), ([], 1, []))
        p.config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
