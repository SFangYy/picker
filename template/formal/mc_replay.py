"""Export a single-clock FormalMC VCD as an executable Picker replay."""
import re
from string import Template
from textwrap import indent


def input_events(wave, top, widths):
    """Read the MC VCD's top-level input changes, preserving inter-edge events."""
    scope, codes, declared, events = [], {}, set(), []
    header = True
    with wave.open() as stream:
        for line in stream:
            line = line.strip()
            if line.startswith("$scope "):
                scope.append(line.split()[2])
            elif line.startswith("$upscope "):
                scope.pop()
            elif line.startswith("$var ") and scope == [top]:
                _, _, width, code, name, *_ = line.split()
                name = re.sub(r"\[\d+:\d+\]$", "", name)
                if name in widths:
                    if int(width) != widths[name] or name in declared:
                        raise ValueError(f"ambiguous VCD declaration for input {name}")
                    codes.setdefault(code, []).append(name)
                    declared.add(name)
            elif line == "$enddefinitions $end":
                if missing := widths.keys() - declared:
                    raise ValueError(f"VCD missing top-level inputs: {sorted(missing)}")
                header = False
            elif not header and line.startswith("#"):
                time = int(line[1:])
                if events and time <= events[-1][0]:
                    raise ValueError("expected increasing VCD timestamps")
                events.append((time, {}))
            elif not header and line and line[0].lower() in "01xzb":
                if line[0].lower() == "b":
                    bits, code = line[1:].split()
                else:
                    bits, code = line[0], line[1:]
                for pin in codes.get(code, ()):
                    if not events or not re.fullmatch("[01]+", bits):
                        raise ValueError(f"input {pin} has no concrete timed value")
                    changes = events[-1][1]
                    value = int(bits, 2)
                    if pin in changes and changes[pin] != value:
                        raise ValueError(f"multiple transitions on {pin} at {events[-1][0]}")
                    changes[pin] = value
    if not events or events[0][1].keys() != widths.keys():
        raise ValueError("first VCD timestamp must initialize all DUT inputs")
    return events


_SCRIPT = Template('''"""Replay the FormalMC witness with the matching Picker DUT package on PYTHONPATH."""
import json
from importlib import import_module
from pathlib import Path

DUT = getattr(import_module($package), $dut_class)
CLOCK = $clock
RESET = $reset
OUTPUTS = $outputs
EVENTS = [
$events
]


def check(row):
$check


def main():
    if not __debug__:
        raise SystemExit("Replay requires Python assertions enabled")
    dut = DUT()
    rows = []
    failures = []
    try:
        inputs = dict(EVENTS[0][1])
        for pin in inputs:
            dut.xport[pin].AsImmWrite()

        # Apply the proof's reset initialization before the first witness event.
        for pin, value in inputs.items():
            dut.xport[pin].value = value
        if RESET:
            pin, active = RESET
            dut.xport[pin].value = active
            dut.RefreshComb()
            for level in (1, 0):
                dut.xport[CLOCK].value = level
                dut.RefreshComb()
        inputs[CLOCK] = 0
        for time, changes in EVENTS:
            previous_clock = inputs[CLOCK]
            inputs.update(changes)
            for pin, value in changes.items():
                if pin != CLOCK:
                    dut.xport[pin].value = value
            dut.RefreshComb()
            if CLOCK in changes:
                dut.xport[CLOCK].value = inputs[CLOCK]
                dut.RefreshComb()
            row = {"time": time, **inputs}
            row.update((pin, int(dut.xport[pin].value)) for pin in OUTPUTS)
            rows.append(row)
            if previous_clock == 0 and inputs[CLOCK] == 1:
                try:
                    check(row)
                except AssertionError:
                    failures.append(row)
    finally:
        dut.Finish()
    Path(__file__).with_name("replay.json").write_text(json.dumps(rows, indent=2) + "\\n")
    if not failures:
        raise SystemExit("Original assertion did not fail on a replayed rising edge")
    print("Reproduced on rising edge:", failures[0])


if __name__ == "__main__":
    main()
''')


def write_replay(path, wave, package, design, reset, predicate):
    clock = design["clock"]
    ports = design["ports"]
    widths = {clock: 1}
    widths.update((n, p["width"]) for n, p in ports.items() if p["direction"] == "input")
    if any(p["direction"] not in ("input", "output") for p in ports.values()):
        raise ValueError("inout ports require an explicit replay driver")
    events = input_events(wave, design["top"], widths)
    if events[0][1][clock] != 0:
        raise ValueError("the witness must start with a low clock")
    for time, changes in events[1:]:
        if clock in changes and len(changes) > 1:
            raise ValueError(f"ambiguous ordering of clock and data changes at {time}")
    path.write_text(_SCRIPT.substitute(
        package=repr(package), dut_class=repr("DUT" + design["top"]), clock=repr(clock),
        reset=repr(reset), outputs=repr(tuple(n for n, p in ports.items() if p["direction"] == "output")),
        events="\n".join(f"    ({time}, {changes!r})," for time, changes in events),
        check=indent(predicate.replay_check(), "    ")))
