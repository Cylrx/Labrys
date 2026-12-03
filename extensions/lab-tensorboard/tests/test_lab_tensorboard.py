"""Unit and integration tests for lab-tensorboard."""

from __future__ import annotations

import io
import json
import os
import pty
import stat
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from prompt_toolkit.document import Document
from rich.console import Console

from lab_tensorboard import board, cli, forms, labrys, store, sync, theme
from lab_tensorboard.errors import LabTensorBoardError


def _write_fake_lab(directory: Path, remote_root: Path, log_file: Path) -> Path:
    """Create a self-contained fake `lab` executable matching Labrys's real contract."""
    script = directory / "fake-lab"
    body = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import json, os, shutil, signal, subprocess, sys, time

        REMOTE_ROOT = {str(remote_root)!r}
        LOG_FILE = {str(log_file)!r}
        PID_FILE = {str(directory / "session.pid")!r}

        def record(entry):
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\\n")

        args = sys.argv[1:]
        record(args)

        if args[:2] == ["session", "start"]:
            if "--request-auth" not in args:
                if not sys.stdin.isatty() or not sys.stdout.isatty():
                    print(json.dumps({{
                        "schema_version": 1,
                        "status": "error",
                        "error": "This action requires an interactive terminal.",
                        "code": 2,
                        "target": None,
                        "data": None,
                    }}), flush=True)
                    sys.exit(2)
            if os.environ.get("FAKE_LAB_FAIL_START"):
                print(json.dumps({{
                    "schema_version": 1,
                    "status": "error",
                    "error": "Bad token.",
                    "code": 3,
                    "target": None,
                    "data": None,
                }}), flush=True)
                sys.exit(3)
            with open(PID_FILE, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            print(json.dumps({{
                "schema_version": 1,
                "operation": "session.start",
                "status": "Ready",
                "target": None,
                "data": {{"session": "lab-session-test", "expires_in": 3600}},
            }}), flush=True)
            stop = False
            def _stop(signum, frame):
                global stop
                stop = True
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
            while not stop:
                time.sleep(0.05)
            sys.exit(0)

        if args[:2] == ["session", "close"]:
            if os.path.exists(PID_FILE):
                try:
                    os.kill(int(open(PID_FILE, encoding="utf-8").read().strip()), signal.SIGTERM)
                except OSError:
                    pass
            print(json.dumps({{
                "schema_version": 1,
                "operation": "session.close",
                "status": "ok",
                "target": None,
                "data": {{"closed": True}},
            }}), flush=True)
            sys.exit(0)

        if args[:1] == ["kubectl"]:
            if "--session" in args and args[args.index("--session") + 1] == "bogus":
                sys.stderr.write("Invalid session identifier.\\n")
                sys.exit(2)
            sep = args.index("--")
            kargs = args[sep + 1:]

            if kargs[:1] == ["exec"]:
                cmd_sep = kargs.index("--")
                exec_cmd = kargs[cmd_sep + 1:]
                mapped = [REMOTE_ROOT if arg == "/mnt/shared/tb" else arg for arg in exec_cmd]
                if mapped[0] == "python3":
                    mapped[0] = sys.executable
                stdin_text = sys.stdin.read() if "-i" in kargs[:cmd_sep] else None
                res = subprocess.run(
                    mapped, input=stdin_text, capture_output=True, text=True, check=False
                )
                sys.stdout.write(res.stdout)
                sys.stderr.write(res.stderr)
                if res.returncode != 0:
                    sys.stderr.write(f"command terminated with exit code {{res.returncode}}\\n")
                sys.exit(res.returncode)

            if kargs[:1] == ["cp"]:
                src = kargs[-2]
                dst = kargs[-1]
                if ":" in dst:
                    sys.stderr.write("error: filespec must match the canonical format\\n")
                    sys.exit(1)
                _, remote_path = src.split(":", 1)
                rel = remote_path.removeprefix("/mnt/shared/tb/").lstrip("/")
                full = os.path.join(REMOTE_ROOT, rel)
                sys.stderr.write("Warning: Use tokens from the TokenRequest API\\n")
                sys.stderr.write("tar: Removing leading '/' from member names\\n")
                shutil.copyfile(full, dst)
                sys.exit(0)

        sys.stderr.write(f"Unhandled fake-lab args: {{args}}\\n")
        sys.exit(4)
        """
    )
    script.write_text(body, encoding="utf-8")
    os.chmod(script, 0o755)
    return script


class TestEncryptedStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_file = self.root / "conf" / "state.enc"
        self.key = Fernet.generate_key().decode("ascii")
        self._env = mock.patch.dict(
            os.environ,
            {store.KEY_ENV: self.key, store.STATE_ENV: str(self.state_file)},
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_encrypted_round_trip_history_backup_and_permissions(self) -> None:
        empty = store.load_state(self.state_file)
        self.assertEqual(empty.clusters, {})

        target = store.ClusterTarget(
            namespace="team-ns",
            pod="dev-0",
            remote_dir="/mnt/shared/tb/",
        )
        normalized = store.ClusterTarget.from_dict(target.to_dict())
        self.assertEqual(normalized.remote_dir, "/mnt/shared/tb")

        custom_logdir = self.root / "runs"
        saved = store.set_cluster(
            "cluster-a", normalized, logdir=custom_logdir, path=self.state_file
        )
        self.assertEqual(saved.logdir, custom_logdir.resolve())
        self.assertEqual(stat.S_IMODE(self.state_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state_file.parent.stat().st_mode), 0o700)

        # Ciphertext on disk must NOT contain plaintext strings.
        raw_disk = self.state_file.read_bytes()
        self.assertNotIn(b"cluster-a", raw_disk)
        self.assertNotIn(b"/mnt/shared/tb", raw_disk)

        # Second write creates .bak backup and prepends most recent history values.
        updated_target = store.ClusterTarget(
            namespace="team-ns", pod="dev-1", remote_dir="/mnt/shared/tb"
        )
        saved2 = store.set_cluster("cluster-a", updated_target, path=self.state_file)
        self.assertTrue(self.state_file.with_name("state.enc.bak").is_file())
        self.assertEqual(saved2.candidates("pod"), ["dev-1", "dev-0"])

        # Duration history recording works and deduplicates.
        store.record_duration("24h", path=self.state_file)
        store.record_duration("72h", path=self.state_file)
        store.record_duration("24h", path=self.state_file)
        loaded = store.load_state(self.state_file)
        self.assertEqual(loaded.candidates("duration"), ["24h", "72h"])

        # Existing parent directories must NOT have their permissions stripped.
        shared_dir = self.root / "shared"
        shared_dir.mkdir()
        os.chmod(shared_dir, 0o755)
        store.set_logdir(custom_logdir, path=shared_dir / "state.enc")
        self.assertEqual(stat.S_IMODE(shared_dir.stat().st_mode), 0o755)

        # Wrong key fails cleanly and preserves ciphertext intact.
        wrong_key = Fernet.generate_key().decode("ascii")
        before_bytes = self.state_file.read_bytes()
        with mock.patch.dict(os.environ, {store.KEY_ENV: wrong_key}):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.load_state(self.state_file)
            self.assertEqual(ctx.exception.code, 4)
            self.assertIn("preserved", str(ctx.exception))
        self.assertEqual(self.state_file.read_bytes(), before_bytes)

        # Removing a cluster keeps field history for future Tab completion.
        after_rm = store.remove_cluster("cluster-a", path=self.state_file)
        self.assertEqual(after_rm.clusters, {})
        self.assertEqual(after_rm.candidates("pod"), ["dev-1", "dev-0"])

    def test_validation_matches_labrys_rules(self) -> None:
        for bad_cluster in (
            "",
            "../bad",
            "Bad_Cluster",
            "has.dot",
            "template",
            "-leading",
            "cluster-a\n",
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.validate_cluster_id(bad_cluster)
            self.assertEqual(ctx.exception.code, 2)

        for bad_pod in ("", "a..b", "a.-b", "pod-0\n", "-bad"):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.validate_pod(bad_pod)
            self.assertEqual(ctx.exception.code, 2)

        for bad_dir in ("", "relative/path", "/", "/mnt/../etc", "/mnt/bad\npath", "/mnt\\win"):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.validate_remote_dir(bad_dir)
            self.assertEqual(ctx.exception.code, 2)

        for bad_logdir in ("", "   ", "/tmp/bad\nlogdir"):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.validate_logdir(bad_logdir)
            self.assertEqual(ctx.exception.code, 2)

        for bad_dur in ("", "0h", "72s", "-1h", "10000h", "24h\n", "forever"):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.validate_duration(bad_dur)
            self.assertEqual(ctx.exception.code, 2)

    def test_keychain_errors_non_ascii_key_and_dangling_symlink_return_code_4(self) -> None:
        import subprocess

        # Non-ASCII env key raises code 4 instead of UnicodeEncodeError (code 8).
        with mock.patch.dict(os.environ, {store.KEY_ENV: "非ASCII密钥"}):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store._get_cipher(create_if_missing=False)
            self.assertEqual(ctx.exception.code, 4)

        # Keychain timeout raises code 4 instead of TimeoutExpired (code 8).
        with (
            mock.patch.dict(os.environ, {store.KEY_ENV: ""}),
            mock.patch.object(store.sys, "platform", "darwin"),
            mock.patch.object(store.shutil, "which", return_value="/usr/bin/security"),
            mock.patch.object(
                store.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd="security", timeout=10.0),
            ),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store._keychain_read()
            self.assertEqual(ctx.exception.code, 4)

        # Missing Keychain key (exit 44) with existing state.enc refuses to overwrite ciphertext.
        store.set_logdir(self.root / "runs", path=self.state_file)
        before = self.state_file.read_bytes()
        missing_res = subprocess.CompletedProcess(args=[], returncode=44, stdout="", stderr="")
        with (
            mock.patch.dict(os.environ, {store.KEY_ENV: ""}),
            mock.patch.object(store.sys, "platform", "darwin"),
            mock.patch.object(store.shutil, "which", return_value="/usr/bin/security"),
            mock.patch.object(store.subprocess, "run", return_value=missing_res),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                store.load_state(self.state_file)
            self.assertEqual(ctx.exception.code, 4)
        self.assertEqual(self.state_file.read_bytes(), before)

        # Dangling symlink at state_path is rejected rather than treated as missing state.
        dangling = self.root / "dangling.enc"
        dangling.symlink_to(self.root / "nonexistent-target")
        with self.assertRaises(LabTensorBoardError) as ctx:
            store.load_state(dangling)
        self.assertEqual(ctx.exception.code, 4)


class TestFormsSuggestions(unittest.TestCase):
    def test_candidates_empty_prefix_and_cycle(self) -> None:
        cands = forms.Candidates(["dev-2", "dev-1", "other-0", "dev-2"])
        self.assertEqual(cands.values, ["dev-2", "dev-1", "other-0"])
        self.assertEqual(cands.get_suggestion(None, Document("")).text, "dev-2")
        self.assertEqual(cands.get_suggestion(None, Document("oth")).text, "er-0")
        self.assertIsNone(cands.get_suggestion(None, Document("dev-2")))
        self.assertEqual(cands.cycle(1), "dev-2")
        self.assertEqual(cands.cycle(1), "dev-1")
        self.assertEqual(cands.cycle(-1), "dev-2")

    def test_prompt_duration_and_cluster_form_real_prompt_toolkit_tab_completion(self) -> None:
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        state = store.State().with_history(
            cluster="cluster-a",
            namespace="team-ns",
            pod="dev-0",
            remote_dir="/mnt/shared/tb",
            duration="24h",
        )
        with create_pipe_input() as pipe_in:
            # Send Tab (accept "24h" ghost suggestion) then Enter (submit).
            pipe_in.send_text("\t\r")
            with (
                mock.patch.object(forms.sys.stdin, "isatty", return_value=True),
                mock.patch.object(forms.sys.stdout, "isatty", return_value=True),
                mock.patch.object(
                    forms,
                    "Application",
                    side_effect=lambda *a, **kw: _real_pt_app(pipe_in, DummyOutput(), *a, **kw),
                ),
            ):
                picked = forms.prompt_duration(state)
        self.assertEqual(picked, "24h")

        with create_pipe_input() as pipe_in:
            # Tab+Enter across all 4 fields accepts remembered values cleanly.
            pipe_in.send_text("\t\r\t\r\t\r\t\r")
            with (
                mock.patch.object(forms.sys.stdin, "isatty", return_value=True),
                mock.patch.object(forms.sys.stdout, "isatty", return_value=True),
                mock.patch.object(
                    forms,
                    "Application",
                    side_effect=lambda *a, **kw: _real_pt_app(pipe_in, DummyOutput(), *a, **kw),
                ),
            ):
                cid, target = forms.prompt_cluster_config(state)
        self.assertEqual(cid, "cluster-a")
        self.assertEqual(target.namespace, "team-ns")
        self.assertEqual(target.pod, "dev-0")
        self.assertEqual(target.remote_dir, "/mnt/shared/tb")

    def test_multi_cluster_interactive_edit_preserves_saved_container(self) -> None:
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        state = store.State(
            clusters={
                "cluster-a": store.ClusterTarget("ns-a", "pod-a", "/mnt/a", container="trainer"),
                "cluster-b": store.ClusterTarget("ns-b", "pod-b", "/mnt/b"),
            },
            history={
                "cluster": ["cluster-a", "cluster-b"],
                "namespace": ["ns-a"],
                "pod": ["pod-a"],
                "remote_dir": ["/mnt/a"],
                "duration": [],
            },
        )
        with create_pipe_input() as pipe_in:
            pipe_in.send_text("\t\r\t\r\t\r\t\r")
            with (
                mock.patch.object(forms.sys.stdin, "isatty", return_value=True),
                mock.patch.object(forms.sys.stdout, "isatty", return_value=True),
                mock.patch.object(
                    forms,
                    "Application",
                    side_effect=lambda *a, **kw: _real_pt_app(pipe_in, DummyOutput(), *a, **kw),
                ),
            ):
                cid, target = forms.prompt_cluster_config(state)
        self.assertEqual(cid, "cluster-a")
        self.assertEqual(target.container, "trainer")


def _real_pt_app(pipe_in, dummy_out, *args, **kwargs):
    from prompt_toolkit.application import Application

    return Application(*args, input=pipe_in, output=dummy_out, **kwargs)


class TestSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_rel_path_security(self) -> None:
        self.assertEqual(
            str(sync.validate_rel_path("proj/2026-12-03T10:00:00/events.out.tfevents.100.host.1.0")),
            "proj/2026-12-03T10:00:00/events.out.tfevents.100.host.1.0",
        )
        for bad in (
            "",
            "/etc/events.out.tfevents.1",
            "../events.out.tfevents.1",
            "proj/../../events.out.tfevents.1",
            "proj/exp/secret.txt",
            "proj\\events.out.tfevents.1",
            "proj/events.out.tfevents.1\x00",
        ):
            with self.assertRaises(LabTensorBoardError):
                sync.validate_rel_path(bad)

    def test_manifest_pagination_truncation_and_unsafe_skip(self) -> None:
        page1 = "\n".join(
            [
                json.dumps(["a/events.out.tfevents.1", 10, 1000]),
                json.dumps(["../escape/events.out.tfevents.bad", 10, 1000]),
                json.dumps(["b/events.out.tfevents.2", 20, 2000]),
                '["c/truncated_line',
            ]
        )
        page2 = "\n".join(
            [
                json.dumps(["c/events.out.tfevents.3", 30, 3000]),
                json.dumps({"eof": True}),
            ]
        )
        with mock.patch.object(labrys, "kubectl_exec", side_effect=[page1, page2]) as exec_mock:
            files, skipped = sync.fetch_manifest("sid", "c1", "ns", "pod", "/mnt/shared/tb")

        self.assertEqual([f.rel_path for f in files], [
            "a/events.out.tfevents.1",
            "b/events.out.tfevents.2",
            "c/events.out.tfevents.3",
        ])
        self.assertEqual(skipped, 1)
        second_cmd = exec_mock.call_args_list[1].args[4]
        self.assertEqual(second_cmd[4], "b/events.out.tfevents.2")

    def test_plan_sync_routes_small_growth_to_append_and_new_or_shrunk_to_copy(self) -> None:
        local_root = self.root / "cache"
        unchanged = local_root / "p" / "events.out.tfevents.1"
        unchanged.parent.mkdir(parents=True)
        unchanged.write_bytes(b"hello")
        os.utime(unchanged, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

        growing = local_root / "p" / "events.out.tfevents.2"
        growing.write_bytes(b"prefix")
        os.utime(growing, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

        shrunk = local_root / "p" / "events.out.tfevents.3"
        shrunk.write_bytes(b"longer-old-content")

        remote = [
            sync.RemoteFile("p/events.out.tfevents.1", 5, 1_700_000_000_000_500_000),
            sync.RemoteFile("p/events.out.tfevents.2", 18, 1_700_000_001_000_000_000),
            sync.RemoteFile("p/events.out.tfevents.3", 4, 1_700_000_001_000_000_000),
            sync.RemoteFile("p/events.out.tfevents.4", 8, 1_700_000_001_000_000_000),
        ]
        appends, copies = sync.plan_sync(remote, local_root)
        self.assertEqual([a.item.rel_path for a in appends], ["p/events.out.tfevents.2"])
        self.assertEqual(
            [c.rel_path for c in copies],
            ["p/events.out.tfevents.3", "p/events.out.tfevents.4"],
        )

    def test_staging_filename_omits_tfevents_and_colons_and_handles_oserror(self) -> None:
        target = store.ClusterTarget(namespace="ns", pod="dev-0", remote_dir="/mnt/shared/tb")
        files = [
            sync.RemoteFile("proj/2026-12-03T10:00:00/events.out.tfevents.1", 4, 1_700_000_000_000_000_000),
            sync.RemoteFile("proj/2026-12-03T10:00:00/events.out.tfevents.2", 4, 1_700_000_000_000_000_000),
        ]
        seen_tmp_paths: list[Path] = []

        def fake_cp(session_id, cluster, ns, pod, remote_path, local_path, **kwargs):
            seen_tmp_paths.append(local_path)
            if remote_path.endswith(".1"):
                local_path.write_bytes(b"data")

        with (
            mock.patch.object(sync, "fetch_manifest", return_value=(files, 0)),
            mock.patch.object(labrys, "kubectl_cp", side_effect=fake_cp),
        ):
            res = sync.sync_cluster("sid", "c1", target, self.root)

        self.assertEqual(res.synced_files, 1)
        self.assertIn("Local write failed", res.error or "")
        for p in seen_tmp_paths:
            self.assertNotIn("tfevents", p.name)
            self.assertNotIn(":", p.name)
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_sync_cluster_propagates_session_expiry_and_cancels_pending_work(self) -> None:
        target = store.ClusterTarget(namespace="ns", pod="dev-0", remote_dir="/mnt/shared/tb")
        files = [
            sync.RemoteFile(f"proj/events.out.tfevents.{idx}", 4, 1_700_000_000_000_000_000)
            for idx in range(10)
        ]
        calls = 0

        def expire_cp(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise LabTensorBoardError("Session expired.", 3)

        with (
            mock.patch.object(sync, "fetch_manifest", return_value=(files, 0)),
            mock.patch.object(labrys, "kubectl_cp", side_effect=expire_cp),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                sync.sync_cluster("sid", "c1", target, self.root, max_workers=1)
        self.assertEqual(ctx.exception.code, 3)
        self.assertEqual(calls, 1)

    def test_multi_worker_sync_signals_sibling_cancellation_and_handles_remote_exec_exit_3(self) -> None:
        import threading
        import time

        target = store.ClusterTarget(namespace="ns", pod="dev-0", remote_dir="/mnt/shared/tb")
        files = [
            sync.RemoteFile("proj/events.out.tfevents.1", 4, 1_700_000_000_000_000_000),
            sync.RemoteFile("proj/events.out.tfevents.2", 4, 1_700_000_000_000_000_000),
        ]
        sibling_started = threading.Event()
        sibling_saw_cancel = threading.Event()

        def concurrent_cp(
            session_id, cluster, ns, pod, remote_path, local_path, *, stop_requested=None, **kwargs
        ):
            if remote_path.endswith(".1"):
                sibling_started.wait(timeout=2.0)
                raise LabTensorBoardError("Session expired.", 3)
            sibling_started.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_requested and stop_requested():
                    sibling_saw_cancel.set()
                    raise LabTensorBoardError("Cancelled.", 130)
                time.sleep(0.01)

        with (
            mock.patch.object(sync, "fetch_manifest", return_value=(files, 0)),
            mock.patch.object(labrys, "kubectl_cp", side_effect=concurrent_cp),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                sync.sync_cluster("sid", "c1", target, self.root, max_workers=2)
        self.assertEqual(ctx.exception.code, 3)
        self.assertTrue(sibling_saw_cancel.is_set())

        # Multi-cluster concurrent sync isolates per-cluster errors and preserves order.
        t2 = store.ClusterTarget(namespace="ns", pod="dev-1", remote_dir="/mnt/shared/tb")
        with mock.patch.object(
            sync,
            "fetch_manifest",
            side_effect=lambda sid, cid, *a, **kw: (
                ([], 0) if cid == "c1" else (_ for _ in ()).throw(LabTensorBoardError("broken", 4))
            ),
        ):
            results = sync.sync_all_clusters("sid", [("c1", target), ("c2", t2)], self.root)
        self.assertEqual([r.cluster for r in results], ["c1", "c2"])
        self.assertIsNone(results[0].error)
        self.assertEqual(results[1].error, "broken")

        # Deterministic precedence test: even when sibling raises synthetic 130 BEFORE
        # originating worker raises code 3, code 3 must win (never masked by 130).
        sibling_done = threading.Event()

        def race_cluster(sid, cid, target_obj, logdir, *, stop_requested=None, **kw):
            if cid == "c1":
                raise LabTensorBoardError("Session expired.", 3)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_requested and stop_requested():
                    sibling_done.set()
                    raise LabTensorBoardError("Cancelled.", 130)
                time.sleep(0.002)
            return sync.ClusterSyncResult(cid, target_obj.pod, target_obj.remote_dir, 0, 0, 0)

        with mock.patch.object(sync, "sync_cluster", side_effect=race_cluster):
            with self.assertRaises(LabTensorBoardError) as ctx:
                sync.sync_all_clusters("sid", [("c1", target), ("c2", t2)], self.root)
        self.assertEqual(ctx.exception.code, 3)

    def test_append_batches_split_and_fallback_on_corrupt_crc_frame(self) -> None:
        import base64

        target = store.ClusterTarget(namespace="ns", pod="dev-0", remote_dir="/mnt/shared/tb")
        cluster_root = self.root / "c1"
        p1 = cluster_root / "a" / "events.out.tfevents.1"
        p2 = cluster_root / "b" / "events.out.tfevents.2"
        p1.parent.mkdir(parents=True)
        p2.parent.mkdir(parents=True)
        p1.write_bytes(b"head1")
        p2.write_bytes(b"head2")

        bad_frame = json.dumps(
            {
                "rel": "a/events.out.tfevents.1",
                "off": 5,
                "len": 4,
                "crc": 12345,  # Intentionally wrong CRC32
                "mtime": 2000,
                "b64": base64.b64encode(b"tail").decode("ascii"),
            }
        )
        truncated_line = '{"rel":"b/events.out.tfevents.2","off":5'

        cands = [
            sync.AppendCandidate(
                sync.RemoteFile("a/events.out.tfevents.1", 9, 2000), 5, 5, 0
            ),
            sync.AppendCandidate(
                sync.RemoteFile("b/events.out.tfevents.2", 9, 2000), 5, 5, 0
            ),
        ]
        with mock.patch.object(
            labrys, "kubectl_exec", return_value=f"{bad_frame}\n{truncated_line}\n"
        ):
            synced_files, synced_bytes, fallbacks = sync._apply_append_batches(
                "sid", "c1", target, cands, cluster_root
            )
        self.assertEqual(synced_files, 0)
        self.assertEqual(synced_bytes, 0)
        self.assertEqual(
            [f.rel_path for f in fallbacks],
            ["a/events.out.tfevents.1", "b/events.out.tfevents.2"],
        )
        # Neither file was corrupted by the bad/truncated frames.
        self.assertEqual(p1.read_bytes(), b"head1")
        self.assertEqual(p2.read_bytes(), b"head2")


class TestBoard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.logdir = Path(self._tmp.name) / "runs"
        (self.logdir / "cluster-a").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_find_tensorboard_uses_venv_bin_not_symlink_target(self) -> None:
        base_bin = Path(self._tmp.name) / "base" / "bin"
        venv_bin = Path(self._tmp.name) / "venv" / "bin"
        base_bin.mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        real_py = base_bin / "python3.12"
        real_py.write_text("", encoding="utf-8")
        venv_py = venv_bin / "python"
        venv_py.symlink_to(real_py)
        tb_bin = venv_bin / "tensorboard"
        tb_bin.write_text("", encoding="utf-8")
        with mock.patch.object(board.sys, "executable", str(venv_py)):
            self.assertEqual(board.find_tensorboard(), str(tb_bin))

    def test_resolve_board_target_all_and_filtered_clusters(self) -> None:
        tb_all, _ = board.resolve_board_target(self.logdir, ["cluster-a"], filter_clusters=False)
        self.assertEqual(tb_all, ["--logdir", str(self.logdir.resolve())])

        tb_one, _ = board.resolve_board_target(self.logdir, ["cluster-a"], filter_clusters=True)
        self.assertEqual(tb_one, ["--logdir", str((self.logdir / "cluster-a").resolve())])

        # Watch mode includes clusters whose dirs do not exist yet.
        tb_two, _ = board.resolve_board_target(
            self.logdir, ["cluster-a", "cluster-b"], filter_clusters=True, require_existing=False
        )
        self.assertEqual(tb_two[0], "--logdir_spec")
        self.assertIn("cluster-a:", tb_two[1])
        self.assertIn("cluster-b:", tb_two[1])

    def test_tensorboard_drains_large_stderr_without_deadlock_and_honors_stop(self) -> None:
        noisy_tb = Path(self._tmp.name) / "noisy-tb"
        noisy_tb.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "for i in range(4000):\n"
            "    sys.stderr.write(f'log line {i:05d} ' + 'x' * 50 + '\\n')\n"
            "sys.stderr.write('Fatal bind failure\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(noisy_tb, 0o755)
        with (
            mock.patch.object(board, "_port_accepting", return_value=False),
            mock.patch.object(board, "find_tensorboard", return_value=str(noisy_tb)),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                with board.TensorBoardServer(["--logdir", str(self.logdir)], port=6099):
                    pass
        self.assertEqual(ctx.exception.code, 4)
        self.assertIn("Fatal bind failure", str(ctx.exception))

        slow_tb = Path(self._tmp.name) / "slow-tb"
        slow_tb.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
        os.chmod(slow_tb, 0o755)
        with (
            mock.patch.object(board, "_port_accepting", return_value=False),
            mock.patch.object(board, "find_tensorboard", return_value=str(slow_tb)),
        ):
            with self.assertRaises(LabTensorBoardError) as ctx:
                with board.TensorBoardServer(
                    ["--logdir", str(self.logdir)],
                    port=6098,
                    startup_timeout=20.0,
                    stop_requested=lambda: True,
                ):
                    pass
        self.assertEqual(ctx.exception.code, 130)


class TestSubprocessIntegrationAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.remote_root = self.root / "remote_tb"
        self.logdir = self.root / "local_runs"
        self.state_file = self.root / "state.enc"
        self.lab_log = self.root / "lab_calls.jsonl"
        self.key = Fernet.generate_key().decode("ascii")

        exp_dir = self.remote_root / "proj-x" / "run-2026-12-03T10:00:00"
        exp_dir.mkdir(parents=True)
        self.remote_event = exp_dir / "events.out.tfevents.1700000000.node.1.0"
        self.remote_event.write_bytes(b"tfevent-initial-chunk|")
        (exp_dir / "README.md").write_text("should be ignored", encoding="utf-8")

        self.fake_lab = _write_fake_lab(self.root, self.remote_root, self.lab_log)
        self._env = mock.patch.dict(
            os.environ,
            {
                store.STATE_ENV: str(self.state_file),
                store.KEY_ENV: self.key,
                labrys.LAB_BIN_ENV: str(self.fake_lab),
                "NO_COLOR": "1",
            },
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 0
        return code, out.getvalue(), err.getvalue()

    def test_lab_session_interactive_pty_passes_real_tty_check(self) -> None:
        m_in, s_in = pty.openpty()
        saved_stdin = os.dup(0)
        try:
            os.dup2(s_in, 0)
            os.close(s_in)
            with labrys.LabSession(duration="6h", clusters=["demo-cluster"]) as info:
                self.assertTrue(info.owned)
                self.assertEqual(info.session_id, "lab-session-test")
                self.assertEqual(info.expires_in, 3600)
        finally:
            os.dup2(saved_stdin, 0)
            os.close(saved_stdin)
            os.close(m_in)

        calls = [json.loads(line) for line in self.lab_log.read_text().splitlines()]
        self.assertEqual(calls[0][:2], ["session", "start"])
        self.assertNotIn("--request-auth", calls[0])
        self.assertEqual(calls[1][:3], ["session", "close", "lab-session-test"])

    def test_hybrid_sync_cold_cp_then_append_exec_then_rewrite_fallback(self) -> None:
        code, stdout, stderr = self._run_cli(
            [
                "config",
                "set",
                "demo-cluster",
                "--namespace",
                "team-ns",
                "--pod",
                "my-dev-0",
                "--remote-dir",
                "/mnt/shared/tb",
                "--logdir",
                str(self.logdir),
                "--json",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["operation"], "tensorboard.config.set")

        # 1) Cold sync (also tests placing --cluster before subcommand and default 8m duration).
        code, stdout, stderr = self._run_cli(
            ["--cluster", "demo-cluster", "sync", "--request-auth", "--json"]
        )
        self.assertEqual(code, 0, stderr)
        sync1 = json.loads(stdout)
        self.assertEqual(sync1["data"]["synced_files"], 1)
        calls1 = [json.loads(line) for line in self.lab_log.read_text().splitlines()]
        self.assertIn("8m", calls1[0])

        local_event = (
            self.logdir
            / "demo-cluster"
            / "proj-x"
            / "run-2026-12-03T10:00:00"
            / "events.out.tfevents.1700000000.node.1.0"
        )
        self.assertEqual(local_event.read_bytes(), b"tfevent-initial-chunk|")
        self.assertFalse((local_event.parent / "README.md").exists())

        # 2) Append-only live growth: must use batched exec append (ZERO kubectl cp calls!).
        with open(self.remote_event, "ab") as fh:
            fh.write(b"step-2-metrics|step-3-metrics")
        before_calls = len(self.lab_log.read_text().splitlines())
        code, stdout, stderr = self._run_cli(["sync", "--request-auth", "--json"])
        self.assertEqual(code, 0, stderr)
        sync2 = json.loads(stdout)
        self.assertEqual(sync2["data"]["synced_files"], 1)
        self.assertEqual(sync2["data"]["synced_bytes"], len(b"step-2-metrics|step-3-metrics"))
        self.assertEqual(local_event.read_bytes(), b"tfevent-initial-chunk|step-2-metrics|step-3-metrics")

        new_calls = [
            json.loads(line) for line in self.lab_log.read_text().splitlines()[before_calls:]
        ]
        cp_calls = [c for c in new_calls if "cp" in c]
        self.assertEqual(cp_calls, [])

        # 3) In-place rewrite (tail CRC mismatch despite larger size): falls back to kubectl cp!
        rewritten = b"COMPLETELY-REWRITTEN-PAYLOAD-LONGER-THAN-PREVIOUS-CONTENT-1234567890"
        self.remote_event.write_bytes(rewritten)
        before_calls = len(self.lab_log.read_text().splitlines())
        code, stdout, stderr = self._run_cli(["sync", "--request-auth", "--json"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(local_event.read_bytes(), rewritten)
        new_calls = [
            json.loads(line) for line in self.lab_log.read_text().splitlines()[before_calls:]
        ]
        self.assertTrue(any("cp" in c for c in new_calls))

        # 4) Invalid --session preserves exit code 2.
        code, stdout, _ = self._run_cli(["sync", "--session", "bogus", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["code"], 2)

        # 5) Human output matches Labrys visual tokens.
        code, stdout, stderr = self._run_cli(["config", "show"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("◆ lab  /  TensorBoard config", stdout)
        self.assertIn("my-dev-0", stdout)

    def test_watch_session_expiry_triggers_desktop_notification_and_exit_3(self) -> None:
        store.set_cluster(
            "demo-cluster",
            store.ClusterTarget(namespace="team-ns", pod="my-dev-0", remote_dir="/mnt/shared/tb"),
            logdir=self.logdir,
        )

        class FakeServer:
            url = "http://127.0.0.1:6099"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def is_alive(self) -> bool:
                return True

            def open_browser(self) -> None:
                pass

        with (
            mock.patch.object(board, "TensorBoardServer", return_value=FakeServer()),
            mock.patch.object(board, "notify_desktop") as notify_mock,
            mock.patch.object(labrys.LabSession, "is_alive", return_value=False),
        ):
            code, _, err = self._run_cli(
                ["--request-auth", "-d", "24h", "--no-open", "--port", "6099"]
            )
        self.assertEqual(code, 3, err)
        self.assertIn("lab-tensorboard --offline", err)
        notify_mock.assert_called_once()

    def test_watch_checks_port_before_requesting_labrys_session(self) -> None:
        store.set_cluster(
            "demo-cluster",
            store.ClusterTarget(namespace="team-ns", pod="my-dev-0", remote_dir="/mnt/shared/tb"),
            logdir=self.logdir,
        )
        with (
            mock.patch.object(board, "_port_accepting", return_value=True),
            mock.patch.object(labrys, "LabSession") as session_cls,
        ):
            code, _, err = self._run_cli(["--request-auth", "-d", "24h", "--port", "6006"])
        self.assertEqual(code, 4)
        self.assertIn("already in use", err)
        session_cls.assert_not_called()

    def test_cli_flag_guards_remote_exec_exit_3_and_ctrl_c_initial_sync(self) -> None:
        # --offline sync must fail with exit code 2 instead of syncing online.
        code, _, err = self._run_cli(["--offline", "sync"])
        self.assertEqual(code, 2)
        self.assertIn("--offline", err)

        # --logdir placed before `config set` must not be clobbered to None.
        custom = self.root / "custom-cache"
        code, stdout, stderr = self._run_cli(
            [
                "--logdir",
                str(custom),
                "config",
                "set",
                "demo-cluster",
                "--namespace",
                "team-ns",
                "--pod",
                "my-dev-0",
                "--container",
                "main",
                "--remote-dir",
                "/mnt/shared/tb",
                "--json",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["data"]["logdir"], str(custom.resolve()))

        # `config show` displays pod/container cleanly.
        code, stdout, stderr = self._run_cli(["config", "show"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("my-dev-0/main", stdout)

        # Empty --duration and empty --container must be rejected with code 2.
        code, _, _ = self._run_cli(["sync", "--duration", ""])
        self.assertEqual(code, 2)
        code, _, _ = self._run_cli(
            [
                "config",
                "set",
                "demo-cluster",
                "--namespace",
                "team-ns",
                "--pod",
                "my-dev-0",
                "--remote-dir",
                "/mnt/shared/tb",
                "--container",
                "",
            ]
        )
        self.assertEqual(code, 2)

        # Remote kubectl exec exit code 3 (with trailer) must map to cluster error 4, NOT code 3.
        with self.assertRaises(LabTensorBoardError) as ctx:
            labrys.kubectl_exec(
                "lab-session-test",
                "demo-cluster",
                "team-ns",
                "my-dev-0",
                ["python3", "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
            )
        self.assertEqual(ctx.exception.code, 4)
        self.assertEqual(str(ctx.exception), "boom")

        # Ctrl+C during initial watch sync must exit 130 with ZERO desktop notification.
        def sigint_during_sync(session_id, selected, logdir, *, stop_requested=None):
            os.kill(os.getpid(), signal.SIGINT)
            raise LabTensorBoardError("Session ended by SIGINT.", 3)

        import signal

        with (
            mock.patch.object(board, "_port_accepting", return_value=False),
            mock.patch.object(sync, "sync_all_clusters", side_effect=sigint_during_sync),
            mock.patch.object(board, "notify_desktop") as notify_mock,
        ):
            code, _, _ = self._run_cli(
                ["--request-auth", "-d", "24h", "--no-open", "--port", "6099"]
            )
        self.assertEqual(code, 130)
        notify_mock.assert_not_called()

    def test_clean_stderr_preserves_exec_error_before_exit_trailer(self) -> None:
        raw = (
            "Warning: Use tokens from the TokenRequest API\n"
            "Remote directory not found: /mnt/missing\n"
            "command terminated with exit code 2\n"
        )
        self.assertEqual(labrys._clean_stderr(raw), "Remote directory not found: /mnt/missing")


class TestThemeVisuals(unittest.TestCase):
    def test_control_chars_escaped_and_formatters(self) -> None:
        buf = io.StringIO()
        out = Console(file=buf, theme=theme.THEME, no_color=True, markup=False, highlight=False)
        theme.heading("TensorBoard", "cluster-a · every 30s", out=out)
        theme.success("Synced 2 files", "1.5 KiB", out=out)
        theme.note("unsafe\x1b[31mseq", out=out)
        rendered = buf.getvalue()
        self.assertIn("◆ lab  /  TensorBoard", rendered)
        self.assertIn("cluster-a · every 30s", rendered)
        self.assertIn("✓ Synced 2 files  1.5 KiB", rendered)
        self.assertIn("\\x1b[31mseq", rendered)

        self.assertEqual(theme.format_bytes(512), "512 B")
        self.assertEqual(theme.format_bytes(2048), "2.0 KiB")
        self.assertEqual(theme.format_duration(45), "45s")
        self.assertEqual(theme.format_duration(3660), "1h 1m")
        self.assertEqual(theme.format_duration(72 * 3600), "72h")


if __name__ == "__main__":
    unittest.main()
