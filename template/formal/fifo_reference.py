"""Portable Property IR v1 reference queue for the M1 two-entry FIFO."""

from . import property_ir


def build_fifo_reference_ir(*, include_invariants=True, omit_invariants=()):
    """Return the FIFO specification, optionally dropping named invariants.

    Invariant names are stored in their source_loc snippets.
    """
    spec = dict(
        schema_version=1,
        default_sampling="before_edge",
        signals={},
        nodes=[],
        ghost_state=[
            dict(name="ref_count", width=2, signed=False, reset_value=0),
            dict(name="ref_slot0", width=8, signed=False),
            dict(name="ref_slot1", width=8, signed=False),
        ],
        ghost_update={},
        **{group: [] for group in property_ir.GROUPS},
    )

    def emit(op, width, *args, **fields):
        nodes = spec["nodes"]
        snippet = fields.get("name", op)
        nodes.append(
            dict(
                op=op,
                width=width,
                signed=False,
                args=list(args),
                source_loc=dict(
                    file="fifo_reference.py", line=1, col=0, snippet=snippet
                ),
                **fields,
            )
        )
        return len(nodes) - 1

    def signal(name, width):
        spec["signals"][name] = dict(width=width, signed=False)
        return emit("signal", width, name=name, phase="before_edge")

    def check(group, root, name):
        loc = dict(spec["nodes"][root]["source_loc"], snippet=name)
        spec[group].append(dict(root=root, source_loc=loc))

    ref_count, head, tail = (
        emit("ghost", decl["width"], name=decl["name"]) for decl in spec["ghost_state"]
    )
    reset = signal("reset", 1)
    enq_valid = signal("enq_valid", 1)
    enq_data = signal("enq_data", 8)
    deq_ready = signal("deq_ready", 1)
    deq_valid = signal("deq_valid", 1)
    deq_data = signal("deq_data", 8)

    zero, one, two = (emit("const", 2, value=value) for value in range(3))
    empty = emit("eq", 1, ref_count, zero)
    nonempty = emit("not", 1, empty)
    full = emit("eq", 1, ref_count, two)
    pop = emit("and", 1, nonempty, deq_ready)
    ready = emit("or", 1, emit("lt", 1, ref_count, two), pop)
    push = emit("and", 1, enq_valid, ready)

    # Remove the old head first, then append at the resulting length. All
    # three update roots read the same old snapshot.
    remaining = emit("mux", 2, pop, emit("sub", 2, ref_count, one), ref_count)
    append_at_head = emit("and", 1, push, emit("eq", 1, remaining, zero))
    append_at_tail = emit("and", 1, push, emit("eq", 1, remaining, one))
    shift_head = emit("and", 1, pop, full)
    count_after = emit("mux", 2, push, emit("add", 2, remaining, one), remaining)
    head_after_pop = emit("mux", 8, shift_head, tail, head)
    head_after = emit("mux", 8, append_at_head, enq_data, head_after_pop)
    tail_after = emit("mux", 8, append_at_tail, enq_data, tail)
    spec["ghost_update"] = dict(
        ref_count=emit("mux", 2, reset, zero, count_after),
        ref_slot0=emit("mux", 8, reset, head, head_after),
        ref_slot1=emit("mux", 8, reset, tail, tail_after),
    )
    check("assumes", emit("not", 1, reset), "reset_inactive")
    matches = emit("and", 1, nonempty, emit("eq", 1, deq_data, head))
    check(
        "assertions", emit("or", 1, emit("not", 1, deq_valid), matches), "dequeue_head"
    )
    if include_invariants:
        count = signal("count", 2)
        rptr = signal("rptr", 1)
        wptr = signal("wptr", 1)
        slot0 = signal("slot0", 8)
        slot1 = signal("slot1", 8)
        dut_head = emit("mux", 8, rptr, slot1, slot0)
        dut_tail = emit("mux", 8, rptr, slot0, slot1)
        parity = emit("wrap", 1, count)
        invariants = {
            "count_bound": emit("le", 1, count, two),
            "count_correspondence": emit("eq", 1, ref_count, count),
            "pointer_parity": emit("eq", 1, emit("xor", 1, rptr, wptr), parity),
            "head_correspondence": emit("or", 1, empty, emit("eq", 1, head, dut_head)),
            "tail_correspondence": emit(
                "or", 1, emit("not", 1, full), emit("eq", 1, tail, dut_tail)
            ),
        }
        omitted = set(omit_invariants)
        if unknown := omitted - invariants.keys():
            raise ValueError(f"unknown FIFO invariants: {sorted(unknown)}")
        for name, root in invariants.items():
            if name not in omitted:
                check("invariants", root, name)
    property_ir.validate_property_ir(spec)
    return spec
