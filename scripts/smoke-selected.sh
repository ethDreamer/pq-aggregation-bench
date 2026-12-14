#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
image=${1:?Expected a built benchmark image}
smoke_dir=$(mktemp -d "${TMPDIR:-/tmp}/pq-selected-smoke.XXXXXX")
trap 'rm -rf "$smoke_dir"' EXIT
mkdir "$smoke_dir/results" "$smoke_dir/fixtures"
args=(--rm --network none --user "$(id -u):$(id -g)" --cpus 2 --memory 6g
      -v "$smoke_dir/results:/results" -v "$smoke_dir/fixtures:/fixtures")
docker run "${args[@]}" "$image" --list-tests | tee "$smoke_dir/list.txt"
for name in committee-proof slot-merge round2 round3 prune; do
    docker run "${args[@]}" "$image" --test "$name" --sizes 64 8192 --reps 1 \
        --execution native --output "/results/$name" > "$smoke_dir/$name.log" 2>&1 || {
        cat "$smoke_dir/$name.log"; exit 1;
    }
done
docker run "${args[@]}" "$image" --test slot-merge --sizes 64 8192 --reps 1 \
    --execution native --output /results/slot-merge --resume > "$smoke_dir/resume.log"
if docker run "${args[@]}" "$image" --test round2 --sizes 64 8192 --reps 1 \
    --execution native --output /results/slot-merge --resume; then
    echo "Accepted different selected workload on resume" >&2; exit 1
fi
python3 - "$smoke_dir/results" <<'PY'
import json
from pathlib import Path
import sys
from render_table import read_saved_run
from selected_cases import render_selected
root = Path(sys.argv[1])
for test in ('committee-proof', 'slot-merge', 'round2', 'round3', 'prune'):
    manifest, rows = read_saved_run(root / test)
    assert len(rows) == 2
    assert {r['test'] for r in rows} == {test}
    for row in rows:
        assert row['all_proofs_verified'] and row['missing_claims_rejected'] and row['wrong_message_rejected']
        expected_messages = {'committee-proof': 1, 'slot-merge': 1, 'round2': 2, 'round3': 3, 'prune': 2}[test]
        assert row['output_messages'] == expected_messages
    assert render_selected(manifest, rows, markdown=True) == (root / test / 'results.md').read_text()
    assert read_saved_run(root/test/'summary.json')[1] == rows
print('Selected real proofs, negative checks, reporting and resume isolation verified')
PY
backend=$(docker run "${args[@]}" --entrypoint python3 "$image" -c \
    'import json; print(json.load(open("/opt/pq-bench/build.json")).get("backend", ""))')
if [[ $backend == leanvm-in-process ]]; then
    tier_case=(--execution native --test committee-proof --sizes 64 --reps 1)
    docker run "${args[@]}" "$image" "${tier_case[@]}" --output /results/forced-tier --leanvm-tier base
    docker run "${args[@]}" "$image" "${tier_case[@]}" --output /results/forced-tier --leanvm-tier base --resume
    if docker run "${args[@]}" "$image" "${tier_case[@]}" --output /results/forced-tier --resume; then
        echo "Accepted a switch from forced to automatic tier on resume" >&2; exit 1
    fi
    if docker run "${args[@]}" "$image" "${tier_case[@]}" --output /results/invalid-tier \
            --leanvm-tier no-such-tier > "$smoke_dir/invalid-tier.log" 2>&1; then
        echo "Accepted an unavailable leanVM tier" >&2; exit 1
    fi
    grep -q 'Available tiers:' "$smoke_dir/invalid-tier.log"
    test ! -e "$smoke_dir/results/invalid-tier/run.json"
    python3 - "$smoke_dir/results" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
for name, requested in [('committee-proof', None), ('forced-tier', 'base')]:
    directory = root / name
    report = json.loads((directory / 'summary.json').read_text())
    manifest = report['run']
    runtime = manifest['build']['runtime_dispatch']
    assert manifest['settings']['leanvm_tier'] == requested
    assert runtime['cpu_tier'] == (requested or runtime['available_tiers'][0])
    assert all(case['all_proofs_verified'] for case in report['cases'])
    for case in report['cases']:
        rpc = json.loads((directory / 'cases' / f"{case['case_id']}-sidecar.rpc.json").read_text())
        assert rpc['runtime'] == runtime
        assert {request['operation'] for request in rpc['requests']} == {'aggregate', 'verify'}
print('Automatic and forced leanVM dispatch, proofs and resume isolation verified')
PY
fi
# Small 16-message fixture pack independently verifies real signatures and grouping.
docker run "${args[@]}" --entrypoint pq-geometry-fixtures "$image" /fixtures/multi-smoke 16 2 16
docker run -i "${args[@]}" --entrypoint python3 "$image" - <<'PY'
from pathlib import Path
from types import SimpleNamespace
import sys
sys.path.insert(0, '/opt/pq-bench')
import run
from environment import hardware
args = SimpleNamespace(sidecar=None, generator=run.executable('pq-geometry-fixtures'), timeout=600,
                       cpu_profile='auto', leanvm_tier=None, build_info=Path('/opt/pq-bench/build.json'))
manifest = {'build': run.build_info(args, hardware()), 'settings': {'prover_threads': 2}}
records = [p.read_bytes() for p in sorted(Path('/fixtures/multi-smoke').glob('key-*.bin'))]
assert len(records) == len({r[:32] for r in records}) == len({r[32:64] for r in records}) == 16
assert {r[64:68] for r in records} == {(32768).to_bytes(4, 'little')}
with run.open_sidecar(args, manifest, Path('/results/multi-smoke.log')) as (connection, _):
    children = [run.prove(connection, [], [r], run.claims_for([r]))[0] for r in records]
    expected = run.claims_for(records)
    pair = run.prove(connection, children, [], expected)[0]
    run.check_wrong_message(connection, pair)
    assert not connection.verify((run.claims_for(records[:-1]), pair[1]))
print('Real 16-message merge and negative checks passed (16 disjoint one-signature inputs)')
PY
