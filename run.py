#!/usr/bin/env python3
"""Benchmark rate-2 leanVM committee proofs and recursive slot aggregation."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import tempfile
import time
from uuid import uuid4

from environment import hardware, session_fingerprint
from fixture_bundle import (
    BUNDLE_DIRECTORY, FIXTURE_FORMAT, MAX_PRIOR_RECORDS, MAX_RECORDS, PRIOR_SLOT_NAMES,
    RECORD_SIZE, SIZES,
)
from fixture_bundle import digest_records, fresh_committee_count, load_manifest, slot_geometry
from report import measured_rows, render_mean_stdev, save_json, warmed_timings, write_report

from selected_cases import TESTS, WORKLOAD_VERSION, case_plan, render_selected, run_selected_case

LOG_INV_RATE = 2
_LAST_BACKEND_MS = None
CPU_PROFILES = ("auto", "generic", "portable", "avx2", "avx2-gfni", "avx512")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def u64(value):
    return struct.pack("<Q", value)


def frame(data):
    return u64(len(data)) + data


def field(data, offset):
    require(offset + 8 <= len(data), "Missing sidecar field length")
    length, = struct.unpack_from("<Q", data, offset)
    end = offset + 8 + length
    require(end <= len(data), "Truncated sidecar field")
    return data[offset + 8:end], end


class Sidecar:
    def __init__(self, client, stream):
        self.client = client
        self.stream = stream
        hello = self.read()
        require(hello[:8] == b"leanvmsc", "Expected benchmark worker hello")
        self.wire_version = int.from_bytes(hello[8:12], "little")
        require(self.wire_version in (1, 2), "Unsupported worker wire version")
        self.rpc_timings = []
        self.runtime = None
        require(len(hello) >= 20, "Truncated sidecar hello")
        self.max_request, = struct.unpack_from("<Q", hello, 12)
        verifier, offset = field(hello, 20)
        prover, end = field(hello, offset)
        if self.wire_version == 2:
            runtime, end = field(hello, end)
            self.runtime = json.loads(runtime)
        require(
            end == len(hello) and verifier == b"leanvm-v1" and prover == b"experimental",
            "Expected the leanvm-v1 verifier and experimental prover",
        )

    def read(self):
        prefix = self.stream.read(8)
        require(len(prefix) == 8, "Missing sidecar response")
        length, = struct.unpack("<Q", prefix)
        require(length <= 256 * 1024 * 1024, "Oversized sidecar response")
        data = self.stream.read(length)
        require(len(data) == length, "Truncated sidecar response")
        return data

    def request(self, body):
        global _LAST_BACKEND_MS
        require(len(body) <= self.max_request, "Request exceeds the sidecar limit")
        start = time.perf_counter_ns()
        self.client.sendall(frame(body))
        response = self.read()
        require(response and response[0] == 0, f"Sidecar rejected request: {response[:200]!r}")
        payload = response[1:]
        roundtrip_ms = (time.perf_counter_ns() - start) / 1e6
        if self.wire_version == 2:
            require(len(payload) >= 8, "Missing internal operation timer")
            elapsed, = struct.unpack("<d", payload[-8:])
            require(math.isfinite(elapsed) and elapsed >= 0, "Invalid internal operation timer")
            payload = payload[:-8]
            _LAST_BACKEND_MS = elapsed
            self.rpc_timings.append({"operation": "aggregate" if body[0] == 1 else "verify",
                                     "backend_ms": elapsed, "roundtrip_ms": roundtrip_ms})
        return payload

    def aggregate(self, children, records, output_claims=None):
        body = bytes((1, LOG_INV_RATE)) + u64(len(children))
        body += b"".join(frame(claims) + frame(proof) for claims, proof in children)
        body += u64(len(records)) + b"".join(records) + u64(0) + u64(0)
        body += b"\x00" if output_claims is None else b"\x01" + frame(output_claims)
        response = self.request(body)
        claims, offset = field(response, 0)
        proof, end = field(response, offset)
        require(end == len(response) and proof, "Invalid aggregate response")
        return claims, proof

    def verify(self, pair):
        claims, proof = pair
        response = self.request(b"\x02" + frame(claims) + frame(proof))
        require(response in (b"\x00", b"\x01"), "Invalid verification response")
        return response == b"\x01"


@contextmanager
def run_lock(path, *, blocking):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"Another benchmark process is using {path.parent}") from error
        yield


@contextmanager
def open_sidecar(args, manifest, log_path):
    settings = manifest["settings"]
    expected_runtime = manifest["build"].get("runtime_dispatch")
    # A short socket path works with the Unix socket limits on Linux and macOS.
    with tempfile.TemporaryDirectory(prefix="pq-bench-", dir="/tmp") as temporary:
        path = Path(temporary) / "sidecar.sock"
        with log_path.open("w", encoding="utf-8") as log:
            start = time.monotonic()
            process = subprocess.Popen(
                [args.sidecar, "--socket", str(path), "--threads", str(settings["prover_threads"])],
                stdout=log, stderr=log, env=worker_environment(settings.get("leanvm_tier")),
            )
            connection = None
            try:
                while not path.exists():
                    require(process.poll() is None, f"Sidecar exited during startup. See {log_path}")
                    require(time.monotonic() - start < args.timeout, f"Sidecar startup timed out. See {log_path}")
                    time.sleep(0.05)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(args.timeout)
                    client.connect(str(path))
                    with client.makefile("rb") as stream:
                        connection = Sidecar(client, stream)
                        if expected_runtime is not None:
                            require(connection.runtime == expected_runtime,
                                    f"Worker dispatch {connection.runtime!r} differs from "
                                    f"the run manifest {expected_runtime!r}. See {log_path}")
                        yield connection, time.monotonic() - start
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                if connection is not None and connection.wire_version == 2:
                    save_json(log_path.with_suffix(".rpc.json"), {"runtime": connection.runtime, "requests": connection.rpc_timings})


def claims_for(records):
    claims = sorted({record[:64] for record in records})
    require(len(claims) == len(records), "Duplicate claims would understate benchmark work")
    return u64(len(claims)) + b"".join(claims) + u64(0) + b"\x00"


def prepare_fixtures(args, manifest, count, slots_back=0):
    start = time.monotonic()
    build = manifest["build"]
    workers = 0
    bundle = build["fixture_bundle"]
    segment = PRIOR_SLOT_NAMES[slots_back - 1] if slots_back else None
    cache_suffix = segment.replace("_", "-") if segment else ""
    label = f" {cache_suffix}" if cache_suffix else ""
    if bundle:
        fixture_source = "bundle"
        print(f"  Loading {count} pre-generated{label} fixtures from the image", flush=True)
        with (BUNDLE_DIRECTORY / "fixtures.bin").open("rb") as payload:
            if slots_back:
                payload.seek((MAX_RECORDS + (slots_back - 1) * MAX_PRIOR_RECORDS) * RECORD_SIZE)
            records = [payload.read(RECORD_SIZE) for _ in range(count)]
    else:
        fixture_source = "cache"
        directory = args.fixture_cache / FIXTURE_FORMAT / build["leanvm_revision"]
        if cache_suffix:
            directory /= cache_suffix
        directory.mkdir(parents=True, exist_ok=True)
        with run_lock(directory / ".lock", blocking=True):
            paths = [directory / f"key-{index:05}.bin" for index in range(count)]
            missing = sum(not path.is_file() for path in paths)
            if missing:
                fixture_source = "generated"
                workers = min(missing, manifest["settings"]["fixture_threads"])
                print(f"  Generating {missing}{label} fixtures; {count - missing} already cached", flush=True)
                command = [args.generator, str(directory), str(count), str(workers), "1"]
                if cache_suffix:
                    command.append(f"--{cache_suffix}")
                subprocess.run(command, check=True)
            else:
                print(f"  Reusing {count} cached{label} fixtures", flush=True)
            records = [path.read_bytes() for path in paths]

    digest = digest_records(records, slots_back)
    if bundle:
        prefixes = (bundle[segment] if segment else bundle)["prefix_sha256"]
        require(digest == prefixes[str(count)], "Bundled fixture prefix failed its SHA-256 check")
    return records, {
        "fixture_source": fixture_source,
        "fixture_sha256": digest,
        "fixture_preparation_seconds": time.monotonic() - start,
        "fixture_workers_used": workers,
    }


def timed(call):
    global _LAST_BACKEND_MS
    _LAST_BACKEND_MS = None
    start = time.perf_counter_ns()
    value = call()
    return value, _LAST_BACKEND_MS if _LAST_BACKEND_MS is not None else (time.perf_counter_ns() - start) / 1e6


def stats(samples):
    return {
        "samples_ms": samples,
        "median_ms": statistics.median(samples),
        "min_ms": min(samples),
        "max_ms": max(samples),
    }


def verify_claims(connection, pair, expected_claims):
    require(pair[0] == expected_claims, "Aggregate claims differ from the expected claim union")
    valid, verify_ms = timed(lambda: connection.verify(pair))
    require(valid, "Sidecar rejected its own proof")
    return verify_ms


def prove(connection, children, records, expected_claims):
    pair, prove_ms = timed(lambda: connection.aggregate(children, records))
    return pair, prove_ms, verify_claims(connection, pair, expected_claims)


def check_wrong_message(connection, pair):
    claims, proof = pair
    wrong = bytearray(claims)
    wrong[8 + 32] ^= 1
    require(not connection.verify((bytes(wrong), proof)), "Verifier accepted a wrong message")


def repeat_proof(repetitions, connection, children, records, claims, label=None):
    proves, verifies, sizes = [], [], []
    for index in range(repetitions):
        pair, prove_ms, verify_ms = prove(connection, children, records, claims)
        proves.append(prove_ms)
        verifies.append(verify_ms)
        sizes.append(len(pair[1]))
        if label:
            print(f"  {label} {index + 1}/{repetitions}: {prove_ms:.1f} ms, verified", flush=True)
    return stats(proves), stats(verifies), sizes


def measure_recursive_rounds(connection, children, fresh_children, third_children,
                             first_claims, second_claims, third_claims, repetitions):
    def sample():
        ready = children[0]
        first_ms = two_round_ms = None
        start = time.perf_counter_ns()
        if len(children) > 1:
            ready, first_ms = timed(lambda: connection.aggregate(children, []))
        improved, improvement_ms = timed(lambda: connection.aggregate([ready, *fresh_children], []))
        if first_ms is not None:
            two_round_ms = (time.perf_counter_ns() - start) / 1e6
        third, third_ms = timed(lambda: connection.aggregate([improved, *third_children], []))
        sequence_ms = (time.perf_counter_ns() - start) / 1e6

        if first_ms is not None:
            verify_claims(connection, ready, first_claims)
        second_verify_ms = verify_claims(connection, improved, second_claims)
        third_verify_ms = verify_claims(connection, third, third_claims)
        # One input proof, no raw signatures: remove the oldest message's claims.
        # Keep this separate from the contiguous round 1–3 sequence timer.
        pruned, prune_ms = timed(lambda: connection.aggregate([third], [], second_claims))
        prune_verify_ms = verify_claims(connection, pruned, second_claims)
        timings = {
            "proposer_improvement": improvement_ms,
            "paired_first_merge": first_ms,
            "two_round_merge": two_round_ms,
            "improved_verify": second_verify_ms,
            "round3_merge": third_ms,
            "round3_verify": third_verify_ms,
            "merge_sequence": sequence_ms,
            "prune": prune_ms,
            "prune_verify": prune_verify_ms,
        }
        return timings, improved, third, pruned

    initial, initial_second, initial_third, initial_pruned = sample()
    check_wrong_message(connection, initial_pruned)
    require(
        not connection.verify((third_claims, initial_pruned[1])),
        "Pruned proof verified against the original unpruned claim set",
    )
    for proof, previous_claims in ((initial_second, first_claims), (initial_third, second_claims)):
        check_wrong_message(connection, proof)
        require(
            not connection.verify((previous_claims, proof[1])),
            "Recursive proof verified against the previous round's incomplete claim set",
        )

    samples = {operation: [] for operation in initial}
    improved_sizes, third_sizes, pruned_sizes = [], [], []
    for index in range(repetitions):
        timings, improved, third, pruned = sample()
        for operation, elapsed_ms in timings.items():
            if elapsed_ms is not None:
                samples[operation].append(elapsed_ms)
        improved_sizes.append(len(improved[1]))
        third_sizes.append(len(third[1]))
        pruned_sizes.append(len(pruned[1]))
        print(
            f"  recursive sequence {index + 1}/{repetitions}: "
            f"round 2 {timings['proposer_improvement']:.1f} ms, "
            f"round 3 {timings['round3_merge']:.1f} ms, "
            f"total {timings['merge_sequence']:.1f} ms; "
            f"separate prune {timings['prune']:.1f} ms, verified",
            flush=True,
        )

    return {
        "first_improvement_ms": initial["proposer_improvement"],
        "first_improved_verify_ms": initial["improved_verify"],
        "first_paired_merge_ms": initial["paired_first_merge"],
        "first_two_round_merge_ms": initial["two_round_merge"],
        "first_round3_merge_ms": initial["round3_merge"],
        "first_round3_verify_ms": initial["round3_verify"],
        "first_merge_sequence_ms": initial["merge_sequence"],
        "first_prune_ms": initial["prune"],
        "first_prune_verify_ms": initial["prune_verify"],
        **{operation: stats(values) if values else None for operation, values in samples.items()},
        "improved_proof_bytes": len(initial_second[1]),
        "warmed_improved_proof_bytes": improved_sizes,
        "improved_wrong_message_rejected": True,
        "improved_incomplete_claims_rejected": True,
        "round3_proof_bytes": len(initial_third[1]),
        "warmed_round3_proof_bytes": third_sizes,
        "round3_wrong_message_rejected": True,
        "round3_incomplete_claims_rejected": True,
        "pruned_proof_bytes": len(initial_pruned[1]),
        "warmed_pruned_proof_bytes": pruned_sizes,
        "pruned_wrong_message_rejected": True,
        "pruned_original_claims_rejected": True,
    }


def prepare_fresh_children(args, manifest, connection, per_committee, count, slots_back):
    records, metadata = prepare_fixtures(args, manifest, count, slots_back)
    children, proving_ms = [], []
    for start in range(0, count, per_committee):
        group = records[start:start + per_committee]
        pair, elapsed_ms, _ = prove(connection, [], group, claims_for(group))
        children.append(pair)
        proving_ms.append(elapsed_ms)
    return records, metadata, children, proving_ms


def run_case(args, manifest, size):
    committees, per_committee = slot_geometry(size)
    count = committees * per_committee
    settings = manifest["settings"]
    result = {
        "run_id": manifest["run_id"],
        "active_validators": size,
        "committees_per_slot": committees,
        "signatures_per_committee": per_committee,
        "signatures_per_slot": count,
        "merge_operations": int(committees > 1),
        "utc_start": utc_now(),
    }
    print(f"N={size}, C={committees}, K={per_committee}", flush=True)
    records, fixture_metadata = prepare_fixtures(args, manifest, count)
    result.update(fixture_metadata)
    expected = claims_for(records)
    groups = [
        records[start:start + per_committee] for start in range(0, len(records), per_committee)
    ]
    group_claims = [claims_for(group) for group in groups]
    repetitions = settings["repetitions"]

    result["load_before"] = os.getloadavg()
    log = args.output / "cases" / f"{size}-sidecar.log"
    with open_sidecar(args, manifest, log) as (connection, startup_seconds):
        result["sidecar_startup_seconds"] = startup_seconds
        children, prove_times, verify_times = [], [], []
        for index, (group, claims) in enumerate(zip(groups, group_claims)):
            pair, prove_ms, verify_ms = prove(connection, [], group, claims)
            children.append(pair)
            prove_times.append(prove_ms)
            verify_times.append(verify_ms)
            print(
                f"  child {index + 1}/{committees}: {prove_ms:.1f} ms, {len(pair[1])} bytes, verified",
                flush=True,
            )
            if index == 0:
                warmed_prove, warmed_verify, sizes = repeat_proof(
                    repetitions, connection, [], group, claims
                )
                result.update(
                    committee_prove=warmed_prove,
                    committee_verify=warmed_verify,
                    committee_proof_bytes=len(pair[1]),
                    warmed_committee_proof_bytes=sizes,
                )
                check_wrong_message(connection, pair)

        result.update(
            initial_child_prove_ms=prove_times,
            initial_child_verify_ms=verify_times,
            child_proof_bytes_total=sum(len(pair[1]) for pair in children),
        )
        if committees > 1:
            merged, first_ms, first_verify_ms = prove(connection, children, [], expected)
            merge, merge_verify, sizes = repeat_proof(
                repetitions, connection, children, [], expected, "merge"
            )
            check_wrong_message(connection, merged)
            result.update(
                first_merge_ms=first_ms,
                first_merge_verify_ms=first_verify_ms,
                proposer_merge=merge,
                final_verify=merge_verify,
                final_proof_bytes=len(merged[1]),
                warmed_final_proof_bytes=sizes,
            )
        else:
            result.update(
                first_merge_ms=None,
                first_merge_verify_ms=None,
                proposer_merge=None,
                final_verify=result["committee_verify"],
                final_proof_bytes=result["committee_proof_bytes"],
                warmed_final_proof_bytes=result["warmed_committee_proof_bytes"],
            )

        fresh_committees = fresh_committee_count(committees)
        fresh_count = fresh_committees * per_committee
        older_records, prior_metadata, fresh_children, fresh_proving_ms = prepare_fresh_children(
            args, manifest, connection, per_committee, fresh_count, 1
        )
        oldest_records, second_prior_metadata, third_children, third_child_proving_ms = prepare_fresh_children(
            args, manifest, connection, per_committee, fresh_count, 2
        )
        second_records = records + older_records
        third_records = second_records + oldest_records
        require(
            len({record[:32] for record in third_records}) == len(third_records),
            "Fixture keys overlap across slots",
        )
        result.update(
            improvement_fan_in=1 + fresh_committees,
            improvement_fresh_proofs=fresh_committees,
            improvement_added_claims=fresh_count,
            improvement_total_claims=len(second_records),
            improvement_message_groups=2,
            prior_slot_fixture=prior_metadata,
            fresh_child_proving_ms=fresh_proving_ms,
            round3_fan_in=1 + fresh_committees,
            round3_fresh_proofs=fresh_committees,
            round3_added_claims=fresh_count,
            round3_total_claims=len(third_records),
            round3_message_groups=3,
            second_prior_slot_fixture=second_prior_metadata,
            round3_child_proving_ms=third_child_proving_ms,
            merge_sequence_requests=2 + int(committees > 1),
            prune_input_proofs=1,
            prune_input_claims=len(third_records),
            prune_retained_claims=len(second_records),
            prune_removed_claims=len(oldest_records),
            prune_input_messages=3,
            prune_retained_messages=2,
        )
        print(
            f"  round 2 and round 3: each takes one ready proof + {fresh_committees} "
            f"fresh prior-slot proofs with {fresh_count} new claims",
            flush=True,
        )
        result.update(measure_recursive_rounds(
            connection, children, fresh_children, third_children, expected,
            claims_for(second_records), claims_for(third_records), repetitions,
        ))

    result.update(
        all_proofs_verified=True,
        wrong_message_rejected=True,
        merged_wrong_message_rejected=True if committees > 1 else None,
        load_after=os.getloadavg(),
        utc_end=utc_now(),
    )
    return result


def positive_integer(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return value


def executable(value):
    path = shutil.which(value)
    if path is None:
        raise ValueError(f"Executable not found: {value}")
    return str(Path(path).resolve())


def select_sidecar(variants, profile, cpu_flags):
    if profile == "auto":
        for candidate in reversed(variants):
            if set(candidate["required_linux_cpu_flags"]) <= cpu_flags:
                return candidate
        raise ValueError("No sidecar build matches the CPU features reported by Linux")

    for candidate in variants:
        if candidate["profile"] != profile:
            continue
        missing = set(candidate["required_linux_cpu_flags"]) - cpu_flags
        require(not missing, f"CPU profile {profile} requires Linux CPU flags: {', '.join(sorted(missing))}")
        return candidate
    raise ValueError(f"CPU profile {profile} is unavailable in this image")


def worker_environment(tier):
    env = os.environ.copy()
    env.pop("LEANVM_TIER", None)
    if tier is not None:
        env["LEANVM_TIER"] = tier
    return env


def describe_worker(worker, tier):
    runtime = json.loads(subprocess.check_output(
        [worker, "--describe"], text=True, env=worker_environment(tier),
    ))
    require(isinstance(runtime, dict) and runtime.get("backend") == "leanvm-in-process",
            "Expected an in-process leanVM worker description")
    available = runtime.get("available_tiers")
    require(isinstance(available, list) and all(isinstance(item, str) for item in available)
            and runtime.get("cpu_tier") in available,
            "Worker description must report its selected and available leanVM tiers")
    return runtime


def build_info(args, resources):
    result = json.loads(args.build_info.read_text(encoding="utf-8"))
    require(re.fullmatch("[0-9a-f]{40}", result["leanvm_revision"]), "Missing full leanVM commit SHA")
    require("experimental_prover" in result["sidecar_cargo_features"], "Expected experimental prover build")
    in_process = result.get("backend") == "leanvm-in-process"
    if in_process:
        require(args.cpu_profile == "auto", "The in-process backend uses upstream runtime CPU dispatch; --cpu-profile must be auto")
        require(not os.environ.get("LEANVM_TIER"), "Unset LEANVM_TIER and use --leanvm-tier to choose a tier")
    else:
        require(args.leanvm_tier is None, "--leanvm-tier requires the in-process leanVM backend")
    variants = result.get("sidecar_variants")
    if variants is None:
        variants = [{
            "profile": "portable",
            "binary": "leanvm-sidecar",
            "required_linux_cpu_flags": [],
            "target_features": [],
            "rustflags": result["rustflags"],
            "sidecar_sha256": result["sidecar_sha256"],
        }]
    selected = select_sidecar(variants, args.cpu_profile, set(resources["cpu_flags"]))
    args.sidecar = executable(args.sidecar or selected["binary"])
    result.update(
        sidecar_cpu_profile=selected["profile"],
        sidecar_binary=Path(args.sidecar).name,
        sidecar_target_features=selected["target_features"],
        sidecar_required_linux_cpu_flags=selected["required_linux_cpu_flags"],
        sidecar_sha256=selected["sidecar_sha256"],
        rustflags=selected["rustflags"],
    )
    for path, key in (
        (args.sidecar, "sidecar_sha256"), (args.generator, "fixture_generator_sha256")
    ):
        with open(path, "rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        require(digest == result[key], f"Executable hash differs from build metadata: {path}")
    if in_process:
        runtime = describe_worker(args.sidecar, None)
        if args.leanvm_tier is not None:
            available = runtime["available_tiers"]
            require(args.leanvm_tier in available,
                    f"leanVM tier {args.leanvm_tier!r} is unavailable on this CPU and worker build. "
                    f"Available tiers: {', '.join(available)}")
            runtime = describe_worker(args.sidecar, args.leanvm_tier)
            require(runtime["cpu_tier"] == args.leanvm_tier,
                    f"Worker selected leanVM tier {runtime['cpu_tier']!r} instead of {args.leanvm_tier!r}")
        result["runtime_dispatch"] = runtime
        result["sidecar_cpu_profile"] = runtime["cpu_tier"]
    result["fixture_bundle"] = (
        load_manifest(BUNDLE_DIRECTORY, result["leanvm_revision"]) if BUNDLE_DIRECTORY.exists() else None
    )
    if result["fixture_bundle"]:
        require(result["fixture_bundle"]["schema_version"] == 3,
                "The bundled image needs both prior-slot fixture sets")
    result["harness_sha256"] = {
        name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
        for name in ("run.py", "environment.py", "fixture_bundle.py", "report.py", "selected_cases.py", "render_table.py")
    }
    return result


def get_manifest(args, resources):
    default_threads = max(1, math.floor(resources["effective_cpu_capacity"]))
    settings = {
        "sizes": sorted(args.sizes),
        "prover_threads": args.threads or default_threads,
        "cpu_profile": args.cpu_profile,
        "fixture_threads": args.fixture_threads or default_threads,
        "repetitions": args.reps,
        "sidecar_timeout_seconds": args.timeout,
        "log_inv_rate": LOG_INV_RATE,
        "fixture_format": FIXTURE_FORMAT,
        "improvement_workload": "prior-slot-append-v2",
        "pruning_workload": "round3-drop-oldest-message-v1",
        "execution": args.execution,
        "host_cpu_model": args.host_cpu_model,
    }
    if args.test:
        settings["selected_cases"] = case_plan(args.test, args.sizes)
        settings["selected_workload_version"] = WORKLOAD_VERSION
    build = build_info(args, resources)
    if build.get("backend") == "leanvm-in-process":
        settings.update(operation_timing="in-process-api-v1", leanvm_tier=args.leanvm_tier)
    else:
        settings["operation_timing"] = "legacy-rpc-v1"
    compatibility = {"schema_version": 1, "hardware": resources, "build": build, "settings": settings}
    path = args.output / "run.json"
    if path.exists():
        require(args.resume, f"{path} already exists. Use --resume or a new output directory.")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for key, value in compatibility.items():
            require(manifest.get(key) == value, f"Cannot resume because {key} changed. Use a new output directory.")
        old_session = manifest["kernel_session"]
        require(
            old_session["digest"] is not None
            and old_session == session_fingerprint(old_session["salt"]),
            "Cannot confirm the same kernel boot. Use a new output directory.",
        )
        return manifest

    require(not args.resume, f"No run manifest at {path}. Start without --resume.")
    require(
        all(item.name == ".lock" for item in args.output.iterdir()),
        f"Output directory is not empty: {args.output}",
    )
    manifest = {
        **compatibility,
        "kernel_session": session_fingerprint(),
        "run_id": uuid4().hex,
        "utc_start": utc_now(),
    }
    save_json(path, manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-tests", action="store_true", help="list selectable workloads and exit")
    parser.add_argument("--test", action="append", choices=TESTS, help="select a workload (repeatable; omitted: historical full suite)")
    parser.add_argument("--sizes", type=int, nargs="+", choices=SIZES, default=SIZES, metavar="N",
                        help="validator counts (default: full sweep: %(choices)s)")
    parser.add_argument("--threads", type=positive_integer, help="prover threads (default: effective CPU capacity)")
    parser.add_argument("--fixture-threads", type=positive_integer,
                        help="fixture workers (default: effective CPU capacity)")
    parser.add_argument("--reps", type=positive_integer, default=5, help="warmed repetitions (default: %(default)s)")
    parser.add_argument("--timeout", type=positive_integer, default=600,
                        help="sidecar startup and socket timeout in seconds (default: %(default)s)")
    parser.add_argument("--output", type=Path, default=os.environ.get("BENCH_OUTPUT", "results"))
    parser.add_argument("--fixture-cache", type=Path, default=os.environ.get("BENCH_FIXTURES", "fixtures"))
    parser.add_argument("--resume", action="store_true", help="skip completed cases in a compatible run")
    parser.add_argument("--execution", choices=("native", "emulated", "unverified"), default="unverified",
                        help="operator declaration for this run (default: %(default)s)")
    parser.add_argument("--host-cpu-model", help="optional host model when running in a VM")
    parser.add_argument("--build-info", type=Path, default=Path(__file__).with_name("build.json"))
    parser.add_argument("--cpu-profile", choices=CPU_PROFILES, default="auto",
                        help="compiled prover CPU profile (default: use the highest supported in the image)")
    parser.add_argument("--leanvm-tier", metavar="TIER",
                        help="force a leanVM tier supported by the in-process worker and CPU (default: upstream automatic dispatch)")
    parser.add_argument("--worker", "--sidecar", dest="sidecar", help="override the selected worker executable with the same digest (--sidecar is a legacy alias)")
    parser.add_argument("--generator", default="pq-geometry-fixtures")
    args = parser.parse_args()
    if args.list_tests:
        for name, description in TESTS.items():
            print(f"{name}: {description}")
        return
    if args.test and len(set(args.test)) != len(args.test):
        parser.error("--test must not contain duplicates")
    if len(set(args.sizes)) != len(args.sizes):
        parser.error("--sizes must not contain duplicates")
    if args.host_cpu_model and (len(args.host_cpu_model) > 160 or not args.host_cpu_model.isprintable()):
        parser.error("--host-cpu-model must contain at most 160 printable characters")
    args.output = args.output.resolve()
    args.fixture_cache = args.fixture_cache.resolve()
    if args.output == args.fixture_cache:
        parser.error("--output and --fixture-cache must be different directories")

    try:
        args.generator = executable(args.generator)
        args.output.mkdir(parents=True, exist_ok=True)
        with run_lock(args.output / ".lock", blocking=False):
            manifest = get_manifest(args, hardware())
            case_directory = args.output / "cases"
            case_directory.mkdir(exist_ok=True)
            rows = measured_rows(args.output, manifest)
            write_report(args.output, manifest, rows)
            if args.test:
                completed = {row["case_id"] for row in rows}
                for case in manifest["settings"]["selected_cases"]:
                    if case["case_id"] in completed:
                        print(f"Skipping completed case {case['case_id']}", flush=True)
                        continue
                    result = run_selected_case(args, manifest, case)
                    save_json(case_directory / f"{case['case_id']}.json", result)
                    rows = measured_rows(args.output, manifest)
                    write_report(args.output, manifest, rows)
                table = render_selected(manifest, rows)
            else:
                completed = {row["active_validators"] for row in rows}
                for size in manifest["settings"]["sizes"]:
                    if size in completed:
                        print(f"Skipping completed case N={size}", flush=True)
                        continue
                    result = run_case(args, manifest, size)
                    save_json(case_directory / f"{size}.json", result)
                    rows = measured_rows(args.output, manifest)
                    write_report(args.output, manifest, rows)
                table = render_mean_stdev(manifest, warmed_timings(rows))
            print(f"Reports written to {args.output}", flush=True)
            print(table, end="", flush=True)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Benchmark failed: {error}\n")


def stop(signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Benchmark interrupted") from None
