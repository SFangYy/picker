"""Compare the SQ loop with a frozen UCAgent test on original and mutated RTL.

Run with --help for inputs. Requires Yosys (or yowasp-yosys), Verilator, Z3Py,
and pytest (the original property file uses pytest markers).
"""
import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import z3

from sq_start import sq_start_ptr_accumulates_store_flow as compact

RUNTIME = Path(__file__).resolve().parents[2] / 'template/formal'
TOP = 'LsqEnqCtrl'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build(root, rtl, aliases):
    root.mkdir()
    package = root / 'model'
    package.mkdir()
    (root / 'design.sv').write_text(rtl)
    outputs = [p for p in aliases.values() if p.startswith(('sqTailPtr_', 'io_fromRename_respStartPtr_'))]
    steps = ['read_verilog -sv design.sv', f'hierarchy -check -top {TOP}', 'proc', 'flatten',
             f'cd {TOP}', 'delete -output o:*']
    for port in outputs:
        steps.extend([f'select -assert-count 1 w:{port}', f'expose w:{port}'])
    steps += ['cd ..', 'opt_clean -purge', 'opt', 'opt_clean -purge', 'rmports', 'check -assert',
              'write_verilog -noattr focused.v']
    (root / 'focus.ys').write_text('\n'.join(steps))
    (root / 'filelist.f').write_text('focused.v\n')
    yosys = shutil.which('yosys') or shutil.which('yowasp-yosys')
    if not yosys:
        raise RuntimeError('Yosys executable required')
    with (root / 'build.log').open('w') as log:
        for command in ([yosys, '-Q', '-s', 'focus.ys'],
                        [sys.executable, RUNTIME / 'export/build_formal.py', TOP, package]):
            subprocess.run(command, cwd=root, stdout=log, stderr=subprocess.STDOUT, check=True)
    return package


def old_by_slot(compiler, original, aliases, ports):
    checks = compiler.edge_checks(original, {a: ports[p] for a, p in aliases.items()}, dut_test=True)
    groups = {i: [] for i in range(1, 8)}
    for kind, check in checks:
        prefix = check.__name__.split()[0]
        slot = int(prefix.removeprefix('respStartPtr_'))
        assert kind == 'assert' and prefix == f'respStartPtr_{slot}'
        groups[slot].append(check)
    assert all(len(group) == 7 for group in groups.values())
    return groups


def compare(root, original, compiler, package, aliases, initial, faulty):
    from formal import formal as runtime
    from formal.trace_log import record_failure

    model = runtime.Formal(package)
    ports = model.design['ports']
    old = old_by_slot(compiler, original, aliases, ports)
    new = runtime.edge_checks(compact, ports, dut_test=True, sample='before_edge')
    assert [p.loop_indices for _, p in new] == [{'slot': i} for i in range(1, 8)]
    free = {p: z3.BitVec(p, meta['width']) for p, meta in ports.items()}
    results = []
    for _, check in new:
        slot = check.loop_indices['slot']

        def reference(frame):
            bound = {a: frame[p] for a, p in aliases.items()}
            return z3.And(*[pred(bound, bound) for pred in old[slot]])

        # Outputs are independent symbolic variables here. Even a broken RTL
        # cannot conceal unequal properties by making the disagreement unreachable.
        solver = z3.Solver()
        solver.set(timeout=30000)
        mismatch = solver.check(z3.Xor(reference(free), check(free, free)))
        if mismatch != z3.unsat:
            raise RuntimeError(f'slot {slot}: equivalence query returned {mismatch}')

        options = dict(depth=1, prove=True, initial=lambda pins: z3.And(*[pins[p] == v for p, v in initial.items()]), timeout_ms=30000)
        old_result = model.check(f'old slot={slot}', lambda pre, post: reference(pre), **options)

        def log_failure(result, witness):
            record_failure(model, check, result, witness, root, f'slot-{slot}', True)

        new_result = model.check(check, on_counterexample=log_failure, **options)
        expected = 'fail' if faulty and slot == 4 else 'proved'
        if old_result.status != expected or new_result.status != expected:
            raise RuntimeError(f'slot {slot}: {old_result.status}, {new_result.status}, expected {expected}')
        row = dict(slot=slot, xor=str(mismatch), old=old_result.status, new=new_result.status)
        if new_result.trace:
            sample = new_result.trace[-1]
            frame = {p: z3.BitVecVal((sample['inputs'] | sample['before'])[p], meta['width']) for p, meta in ports.items()}
            assert z3.is_false(z3.simplify(reference(frame)))
            actual, expected_value = check.comparison(sample)
            row.update(edge=sample['edge'], actual=actual, expected=expected_value)
            # Confirm the failure also survives a real synchronous reset edge.
            # Hold the correct DUT reset for edge 1 and check the enabled property
            # at edge 2 with only request slot 1 marked as StoreFlow.
            stimulus = {aliases[f'v{i}']: int(i == 1) for i in range(7)}
            stimulus[aliases['f1']] = 1 << 17
            prefix = [{'inputs': {'reset': 1}}, {'inputs': {'reset': 0, **stimulus}}]
            def active(pre, post):
                return z3.Implies(pre['reset'] == 0, check(pre, post))

            def log_reset_failure(result, witness):
                record_failure(model, check, result, witness, root, f'post-reset-slot-{slot}', True)

            again = model.check(check.__name__, active, depth=2, prefix=prefix,
                                timeout_ms=30000, on_counterexample=log_reset_failure)
            assert again.status == 'fail' and again.depth == 2
            assert check.comparison(again.trace[-1]) == (0, 1)
            row['after_reset'] = dict(edge=again.depth, actual=0, expected=1)
        results.append(row)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('rtl', type=Path, help='original LsqEnqCtrl.sv')
    parser.add_argument('reference_test', type=Path, help='original pytest file containing all 49 assertions and port bindings')
    parser.add_argument('reference_compiler', type=Path, help='original picker-formal python_checks.py')
    parser.add_argument('output', type=Path, help='new directory for two models and evidence')
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(RUNTIME.parent))
    original = getattr(load('original_sq', args.reference_test), compact.__name__)
    mark, = [m for m in original.pytestmark if m.name == 'formal']
    aliases = mark.kwargs['ports']
    compiler = load('original_compiler', args.reference_compiler)
    rtl = args.rtl.read_text()
    # Only change bit zero of the fourth response when its correct pointer is 1.
    target = 'assign io_fromRename_respStartPtr_4_sqIdx_value =\n    _io_fromRename_respStartPtr_4_sqIdx_new_ptr_T_2[5:0];'
    if rtl.count(target) != 1:
        raise ValueError('mutation site must match exactly once')
    mutant = rtl.replace(target, target[:-1] + " ^ {5'd0, (_io_fromRename_respStartPtr_4_sqIdx_new_ptr_T_2 == 8'd1)};")
    results = {}
    for name, source in [('original', rtl), ('fault', mutant)]:
        package = build(root / name, source, aliases)
        results[name] = compare(root / name, original, compiler, package, aliases, mark.kwargs['initial_inputs'], name == 'fault')
    (root / 'results.json').write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
