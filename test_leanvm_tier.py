"""Test leanVM tier selection and compatibility checks without a native build."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import run


class LeanVmTierTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name).resolve()
        worker = directory / "worker"
        worker.write_bytes(b"worker")
        worker.chmod(0o755)
        generator = directory / "generator"
        generator.write_bytes(b"generator")
        output = directory / "results"
        output.mkdir()
        self.build = {
            "leanvm_revision": "a" * 40,
            "backend": "leanvm-in-process",
            "sidecar_cargo_features": ["experimental_prover", "cpu_tiers"],
            "sidecar_variants": [{
                "profile": "auto",
                "binary": str(worker),
                "target_features": [],
                "required_linux_cpu_flags": [],
                "rustflags": "",
                "sidecar_sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
            }],
            "fixture_generator_sha256": hashlib.sha256(generator.read_bytes()).hexdigest(),
        }
        self.args = SimpleNamespace(
            sidecar=None, generator=str(generator), build_info=directory / "build.json",
            cpu_profile="auto", leanvm_tier=None, output=output, resume=False, sizes=[64],
            threads=1, fixture_threads=1, reps=1, timeout=60, execution="native",
            host_cpu_model=None, test=["committee-proof"],
        )
        self.resources = {"cpu_flags": [], "effective_cpu_capacity": 1}
        self.runtime = {
            "backend": "leanvm-in-process",
            "protocol_version": 1,
            "cpu_tier": "x86v3gfni",
            "available_tiers": ["x86v3gfni", "x86v3clmul", "base"],
        }
        self.write_build()
        for patcher in (
            patch.dict(os.environ),
            patch.object(run, "BUNDLE_DIRECTORY", directory / "no-bundle"),
            patch.object(run, "session_fingerprint", return_value={"digest": "test", "salt": "test"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("LEANVM_TIER", None)
        self.describe = patch.object(run.subprocess, "check_output", side_effect=self.describe_worker)
        self.worker = self.describe.start()
        self.addCleanup(self.describe.stop)

    def write_build(self):
        self.args.build_info.write_text(json.dumps(self.build))

    def describe_worker(self, command, *, text, env):
        self.assertEqual(command, [self.build["sidecar_variants"][0]["binary"], "--describe"])
        self.assertTrue(text)
        return json.dumps({**self.runtime, "cpu_tier": env.get("LEANVM_TIER", self.runtime["cpu_tier"])})

    def manifest(self):
        return run.get_manifest(self.args, self.resources)

    def test_default_and_forced_descriptions(self):
        build = run.build_info(self.args, self.resources)
        self.assertEqual(build["runtime_dispatch"], self.runtime)
        self.assertNotIn("LEANVM_TIER", self.worker.call_args.kwargs["env"])

        self.worker.reset_mock()
        self.args.leanvm_tier = "x86v3clmul"
        manifest = self.manifest()
        self.assertEqual(manifest["settings"]["leanvm_tier"], "x86v3clmul")
        self.assertEqual(manifest["build"]["sidecar_cpu_profile"], "x86v3clmul")
        self.assertEqual(manifest["build"]["runtime_dispatch"]["cpu_tier"], "x86v3clmul")
        environments = [call.kwargs["env"] for call in self.worker.call_args_list]
        self.assertEqual([env.get("LEANVM_TIER") for env in environments], [None, "x86v3clmul"])
        self.assertNotIn("LEANVM_TIER", os.environ)

    def test_rejects_unavailable_tier_without_starting_it(self):
        self.args.leanvm_tier = "armsha3"
        with self.assertRaisesRegex(ValueError, r"unavailable.*Available tiers: x86v3gfni, x86v3clmul, base"):
            self.manifest()
        self.worker.assert_called_once()
        self.assertNotIn("LEANVM_TIER", self.worker.call_args.kwargs["env"])
        self.assertFalse((self.args.output / "run.json").exists())

    def test_rejects_ignored_override(self):
        self.args.leanvm_tier = "x86v3clmul"
        self.worker.side_effect = None
        self.worker.return_value = json.dumps(self.runtime)
        with self.assertRaisesRegex(ValueError, r"selected leanVM tier 'x86v3gfni' instead of 'x86v3clmul'"):
            self.manifest()

    def test_worker_must_confirm_dispatch_before_requests(self):
        self.args.leanvm_tier = "x86v3clmul"
        manifest = self.manifest()
        connection = SimpleNamespace(wire_version=2, runtime=self.runtime, rpc_timings=[])
        log = self.args.output / "worker.log"

        def start_worker(command, **_):
            Path(command[2]).touch()
            return Mock()

        with (patch.object(run.subprocess, "Popen", side_effect=start_worker) as launch,
              patch.object(run.socket, "socket"),
              patch.object(run, "Sidecar", return_value=connection),
              patch.dict(os.environ, LEANVM_TIER="base")):
            with self.assertRaisesRegex(ValueError, "Worker dispatch .* differs from the run manifest"):
                with run.open_sidecar(self.args, manifest, log):
                    self.fail("Worker with mismatched dispatch was allowed to handle requests")

        self.assertEqual(launch.call_args.kwargs["env"]["LEANVM_TIER"], self.args.leanvm_tier)
        self.assertEqual(json.loads(log.with_suffix(".rpc.json").read_text())["requests"], [])

    def test_resume_requires_same_requested_tier_even_when_effective_tier_matches(self):
        original = self.manifest()
        self.assertIsNone(original["settings"]["leanvm_tier"])
        self.args.resume = True
        self.assertEqual(self.manifest(), original)
        self.args.leanvm_tier = self.runtime["cpu_tier"]
        with self.assertRaisesRegex(ValueError, "Cannot resume because settings changed"):
            self.manifest()

    def test_rejects_ambient_override_and_incompatible_profile(self):
        self.args.leanvm_tier = "base"
        with patch.dict(os.environ, LEANVM_TIER="base"):
            with self.assertRaisesRegex(ValueError, "Unset LEANVM_TIER"):
                self.manifest()
        self.args.cpu_profile = "avx2"
        with self.assertRaisesRegex(ValueError, "--cpu-profile must be auto"):
            self.manifest()
        self.worker.assert_not_called()

    def test_legacy_build_rejects_tier_and_still_accepts_profiles(self):
        self.build.pop("backend")
        self.build["sidecar_variants"][0]["profile"] = "avx2"
        self.write_build()
        self.args.cpu_profile = "avx2"
        self.args.leanvm_tier = "base"
        with self.assertRaisesRegex(ValueError, "--leanvm-tier requires the in-process leanVM backend"):
            self.manifest()
        self.args.leanvm_tier = None
        manifest = self.manifest()
        self.assertEqual(manifest["build"]["sidecar_cpu_profile"], "avx2")
        self.assertNotIn("leanvm_tier", manifest["settings"])
        self.worker.assert_not_called()
