"""Native scalar netlist records for the FormalMC 2025.12 VDB writer."""

import re
from string import ascii_letters, digits


def require(ok, field):
    if not ok:
        raise ValueError(f"Unsupported FormalMC VDB layout: {field}")


REF = rb"\x60\x10.."


def ref(n):
    return b"\x60\x10" + n.to_bytes(2, "big")


def readref(b, p):
    require(b[p : p + 2] == b"\x60\x10", "object reference")
    return int.from_bytes(b[p + 2 : p + 4], "big")


def u(n):
    return bytes([n]) if n < 64 else b"\x40" + n.to_bytes(4, "little")


def val(b, p):
    if b[p] == 64:
        return int.from_bytes(b[p + 1 : p + 5], "little"), p + 5
    require(b[p] < 64, "integer encoding")
    return b[p], p + 1


def rows(b, p):
    n, p = val(b, p)
    out = {}
    for _ in range(n):
        net = readref(b, p)
        k, p = val(b, p + 4)
        require(net not in out, "duplicate reverse net")
        out[net] = [
            (readref(b, p + 8 * j), readref(b, p + 8 * j + 4)) for j in range(k)
        ]
        p += k * 8
        require(b[p] == 0, "reverse net terminator")
        p += 1
    return out, p


def instances(b):
    for m in re.finditer(rb"(" + REF + rb")\x20\x00([\x01-\x3f])", b, re.DOTALL):
        p = m.end()
        n = m[2][0]
        if all(b[x : x + 2] == b"\x60\x10" for x in range(p, p + 8 * n, 4)):
            require(b[p + 8 * n] == 0, "instance terminator")
            yield (
                m.start(),
                p + 8 * n + 1,
                readref(b, m.start()),
                [(readref(b, p + 8 * i), readref(b, p + 8 * i + 4)) for i in range(n)],
            )


BASIC = bytes.fromhex("09 18 11 10 1a 32 18 33 1e 14 20 00 00 00 40 34 00 ab 00")
PRIMITIVE = bytes.fromhex(
    "00 00 00 00 00 00 20 00 20 00 0a 68 49 6b 45 6a 45 4d 45 63 b2"
)
# Native cell declarations only. No instance, predicate, target name or wire is imported.
KINDS = [
    (87, ["84", "8d"], "88 89 83 88 a1 8d 8f 3d 80 aa a1"),
    (108, ["a2 41", "a1 41", "8d"], "6a 41 40 41 6b 68"),
    (83, ["81", "8d"], "6a 63 49 68 68 41 40 41 6b 68"),
]


def string(raw):
    return u(len(raw)) + raw


def primitives(stamp):
    headers, ports, meta = bytearray(), bytearray(), bytearray()
    for kind, pin_names, attr in KINDS:
        headers += u(kind) + BASIC + u(kind) + b"\0" + stamp + b"\xff" + bytes(6)
        ports += u(len(pin_names)) + b"\0"
        for i, name in enumerate(pin_names):
            ports += (
                string(bytes.fromhex(name))
                + b"\x20\0\0\0"
                + bytes([2 if i + 1 == len(pin_names) else 1])
                + b"\x20\0\0"
            )
        meta += PRIMITIVE + string(bytes.fromhex(attr))
    return bytes(headers), bytes(ports), bytes(meta)


def scalar(name):
    return name + b"\x20" + bytes(5)


def cell(name, kind, conns, source=b"\x20"):
    return (
        name
        + source
        + bytes(3)
        + ref(kind)
        + b"\x20\0"
        + u(len(conns))
        + b"".join(ref(pin) + ref(net) for pin, net in conns)
        + b"\0"
    )


def netrows(table):
    out = bytearray(u(len(table)))
    for net, conns in table.items():
        points = conns if len(conns) >= 2 else []
        out += ref(net) + u(len(points))
        for obj, port in points:
            out += ref(obj) + ref(port)
        out += b"\0"
    return bytes(out)


def render(b, edits, relocate=lambda n: n):
    """Apply edits in input-file coordinates; only original references are relocated."""

    def block(chunk):
        return re.sub(
            REF, lambda m: ref(relocate(readref(m[0], 0))), chunk, flags=re.DOTALL
        )

    result = bytearray()
    pos = 0
    for start, end, data in sorted(edits, key=lambda e: e[0]):
        require(pos <= start <= end <= len(b), "overlapping sections")
        result += block(b[pos:start]) + data
        pos = end
    return bytes(result) + block(b[pos:])


# MC's native identifier alphabet has two encodings, selected by string length.
_ALPHABET = ascii_letters + digits + "_[]"
_CODES = [
    bytes.fromhex(
        "41 43 48 4a 49 4b 44 46 45 47 4c 4e 4d 4f 60 62 61 63 68 6a 69 6b 64 66 65 67 91 93 98 9a 99 9b 94 96 95 97 9c 9e 9d 9f b0 b2 b1 b3 b8 ba b9 bb b4 b6 b5 b7 a2 a1 a3 a8 aa a9 ab a4 a6 a5 40 bc bd"
    ),
    bytes.fromhex(
        "80 82 81 83 88 8a 89 8b 84 86 85 87 8c 8e 8d 8f a0 a2 a1 a3 a8 aa a9 ab a4 a6 10 12 11 13 18 1a 19 1b 14 16 15 17 1c 1e 1d 1f 30 32 31 33 38 3a 39 3b 34 36 0f 20 22 21 23 28 2a 29 2b 24 3d 35 3c"
    ),
]


def identifier(name):
    codes = _CODES[len(name) % 2]
    return string(bytes(codes[_ALPHABET.index(ch)] for ch in reversed(name)))


def one(items, description):
    items = list(items)
    require(len(items) == 1, description)
    return items[0]


def skip_source(b, pos):
    if b[pos] == 0x20:
        return pos + 1
    if b[pos : pos + 2] == b"\x60\x10":
        return pos + 4
    require(b[pos] == 0x12, "source location")
    pos += 1
    for _ in range(5):
        _, pos = val(b, pos)
    return pos


def port_layout(b, start, ports, net_refs):
    """Match every scalar port by name/direction, then verify the bus port IDs."""
    expected = {}
    for name, port in ports.items():
        width = port["width"]
        for bit in range(width):
            label = name if width == 1 else f"{name}[{bit}]"
            expected[identifier(label)] = (
                name,
                bit,
                1 if port["direction"] == "input" else 2,
            )
    # Records include the scalarized net reference and the vector-port declaration
    # includes the corresponding port-object reference in the same order.
    count = u(len(expected))
    for match in re.finditer(re.escape(count + b"\0"), b[start:]):
        offset = start + match.start()
        pos = offset + len(count)
        nets = {name: [None] * port["width"] for name, port in ports.items()}
        indices = {}
        for index in range(len(expected)):
            if b[pos : pos + 1] != b"\0":
                break
            pos += 1
            if pos >= len(b) or b[pos] >= 64:
                break
            size = b[pos]
            spelling = b[pos : pos + 1 + size]
            pos += 1 + size
            if spelling not in expected or b[pos : pos + 2] != b"\x60\x10":
                break
            name, bit, direction = expected[spelling]
            if (
                b[pos + 4 : pos + 8] != bytes([0, 0, 0, direction])
                or b[pos + 8 : pos + 10] != b"\x60\x10"
            ):
                break
            net = readref(b, pos + 8)
            pos += 12
            if net not in net_refs or (name, bit) in indices:
                break
            indices[name, bit] = index
            nets[name][bit] = net
        else:
            buses, pos = val(b, pos)
            bases = set()
            vectors = {name for name, port in ports.items() if port["width"] > 1}
            require(buses == len(vectors) and buses > 0, "vector port table")
            for _ in range(buses):
                length, p = val(b, pos)
                end = p + length
                name = one(
                    (n for n in vectors if identifier(n) == b[pos:end]), "vector name"
                )
                vectors.remove(name)
                width = len(nets[name])
                require(
                    b[end : end + 2] == b"\x60\x10"
                    and b[end + 4 : end + 8]
                    == bytes(
                        [0, 0, 0, 1 if ports[name]["direction"] == "input" else 2]
                    ),
                    "vector direction",
                )
                right, p = val(b, end + 8)
                left, p = val(b, p)
                size, p = val(b, p)
                require(
                    (right, left, size) == (0, width - 1, width),
                    "descending zero-based bus",
                )
                for bit in reversed(range(width)):
                    bases.add(readref(b, p) - indices[name, bit])
                    p += 4
                pos = p
            return offset, one(bases, "top port-object base"), nets
    raise ValueError("VDB top ports do not match the exported Picker package")


# Format-level primitive opcodes, independent of their allocated object IDs.
_OPS = {2: "zero", 1: "one", 7: "and", 9: "or", 5: "not", 13: "mux", 21: "dff"}


class NativeDesign:
    def __init__(self, b, design):
        self.b = b
        require(
            b[:5] == bytes.fromhex("12 6c 1f 03 0d")
            and b.endswith(bytes.fromhex("40 12 6c 1f 03")),
            "archive signature",
        )
        stamp = b[18:23]
        top = identifier(design["top"])
        marker = top + bytes.fromhex("00 40 34 00 ab 00 01") + stamp + b"\xff"
        directory = one(
            (m.end() for m in re.finditer(re.escape(marker), b)), "top-level view"
        )
        self.directory = directory
        first, p = val(b, directory)
        second, q = val(b, p + 1)
        count, end = val(b, q + 1)
        self.counts = (first, p, second, q, count, end)
        pos = end
        for _ in range(count):
            require(b[pos] == 0, "scalar declaration")
            size, pos = val(b, pos + 1)
            pos = skip_source(b, pos + size)
            require(b[pos : pos + 4] == bytes(4), "scalar attributes")
            pos += 4
        self.net_end = pos
        matches = re.finditer(re.escape(u(count)) + REF, b[pos:], re.DOTALL)
        for candidate in reversed(list(matches)):
            at = pos + candidate.start()
            try:
                table, stop = rows(b, at)
            except (ValueError, IndexError):
                continue
            if stop == len(b) - 5:
                break
        else:
            raise ValueError("Cannot identify the top VDB connection table")
        self.reverse = table
        self.reverse_start = at
        self.port_start, self.port_id, self.ports = port_layout(
            b,
            pos,
            {**design["ports"], design["clock"]: {"width": 1, "direction": "input"}},
            table,
        )
        all_cells = list(instances(b))
        self.cells = [c for c in all_cells if all(n in table for _, n in c[3])]
        require(len(self.cells) >= 2, "top instance list")
        views = sorted({c[2] for c in all_cells})
        first_header = b.index(BASIC) - 1
        self.views_offset = first_header - 1
        require(b[self.views_offset] == len(views) + 1 < 64, "view directory count")
        # The serializer allocates view objects while visiting descriptors in this order.
        boundaries = [first_header] + [
            first_header + m.end()
            for m in re.finditer(re.escape(stamp + b"\xff"), b[first_header:directory])
        ]
        require(len(boundaries) == len(views) + 2, "view directory entries")
        self.types = {}
        for i, view in enumerate(views):
            block = b[boundaries[i] : boundaries[i + 1]]
            at = block.find(BASIC)
            if at < 1 or block[at - 1] not in _OPS:
                continue
            op = _OPS[block[at - 1]]
            pinsets = {tuple(pin for pin, _ in c[3]) for c in all_cells if c[2] == view}
            self.types[op] = (view, one(pinsets, f"{op} primitive pins"))
        top_desc = b[boundaries[-2] : directory]
        self.type_start = boundaries[-2] + one(
            (
                m.start()
                for m in re.finditer(b"\0\0\x12", top_desc)
                if top_desc[skip_source(top_desc, m.start() + 2) :][:2] == b"\0\x02"
            ),
            "top view descriptor",
        )
        # Top view followed by its source location; the next allocation is its first scalar net.
        self.type_id = next(iter(table)) - 2
        self.net_id = max(table) + 1
        self.last = max(obj for pts in table.values() for obj, _ in pts)
        require(
            max(readref(b, m.start()) for m in re.finditer(REF, b, re.DOTALL))
            == self.last,
            "object allocation range",
        )
        require(
            self.instance_id(self.cells[-1][3]) == self.last, "last instance object"
        )
        self.cell_start = self.cells[-2][1]
        length, p = val(b, self.cell_start)
        require(
            b[p + length : p + length + 2] == b"\x60\x10",
            "final instance uses an existing source record",
        )
        count_key = u(len(self.cells))

        # Locate the true instance-list header by parsing the first instance's name and source.
        def first_instance(at):
            p = at + len(count_key)
            if b[p] != 0:
                return False
            try:
                size, p = val(b, p + 1)
                p = skip_source(b, p + size)
            except (ValueError, IndexError):
                return False
            return p + 3 == self.cells[0][0] and b[p : p + 3] == bytes(3)

        self.inst_count = one(
            (
                i
                for i in range(
                    max(self.port_start, self.cells[0][0] - 256), self.cells[0][0]
                )
                if b.startswith(count_key, i) and first_instance(i)
            ),
            "top instance-list header",
        )
        self.constants = {}
        for label in ("zero", "one"):
            if label in self.types:
                view, _ = self.types[label]
                # A rail can exist only in a submodule, or have several equivalent
                # top-level drivers on distinct nets. Only top nets can be bound.
                nets = [conns[0][1] for _, _, k, conns in self.cells if k == view]
                if nets:
                    self.constants[label] = nets[0]

    def instance_id(self, conns):
        candidates = [
            {o for o, p in self.reverse[n] if p == pin}
            for pin, n in conns
            if self.reverse[n]
        ]
        require(bool(candidates), "unindexed instance")
        return one(set.intersection(*candidates), "instance endpoint mapping")

    def write(self, nodes, goal):
        b = self.b
        nw = len(nodes) - 1
        require(
            nodes[-1][0] == "assert" and all(op != "assert" for op, _ in nodes[:-1]),
            "one named assertion",
        )

        def relocate(v):
            return (
                v
                + 3 * (v >= self.type_id)
                + nw * (v >= self.net_id)
                + 7 * (v >= self.port_id)
                + len(nodes) * (v >= self.last)
            )

        require(relocate(self.last) < 65536, "16-bit reference range")
        types = {
            op: (relocate(k), [relocate(p) for p in pins])
            for op, (k, pins) in self.types.items()
        }
        p0 = self.port_id + 3 + nw
        types.update(
            {
                "posedge": (self.type_id, [p0, p0 + 1]),
                "at": (self.type_id + 1, [p0 + 2, p0 + 3, p0 + 4]),
                "assert": (self.type_id + 2, [p0 + 5]),
            }
        )
        table = {
            relocate(n): [(relocate(o), relocate(p)) for o, p in pts]
            for n, pts in self.reverse.items()
        }
        used = {n for _, args in nodes for n in args if n >= 0}
        for n in used:
            if not self.reverse[n]:
                points = [
                    (conns, pin)
                    for _, _, _, conns in self.cells
                    for pin, target in conns
                    if target == n
                ]
                require(len(points) <= 1, "sole endpoint shorthand")
                for conns, pin in points:
                    table[relocate(n)].append(
                        (relocate(self.instance_id(conns)), relocate(pin))
                    )
        nets = []
        records = []
        first = self.net_id + 3

        def wire(n):
            return relocate(n) if n >= 0 else first - n - 1

        for i, (op, args) in enumerate(nodes):
            if op not in types:
                raise ValueError(f"VDB lacks required native primitive {op}")
            kind, pins = types[op]
            args = list(map(wire, args))
            out = first + i
            if op != "assert":
                name = identifier(f"picker_net_{i}")
                require(name not in b, "generated net name collision")
                nets.append(scalar(name))
                table[out] = []
                args.append(out)
            ins = identifier(goal if op == "assert" else f"picker_inst_{i}")
            require(ins not in b, "generated instance name collision")
            pairs = list(zip(pins, args, strict=True))
            obj = relocate(self.last) - len(nodes) + i
            for pin, n in pairs:
                table[n].append((obj, pin))
            records.append(cell(ins, kind, pairs))
        h, p, m = primitives(b[18:23])
        a, aend, c, cend, n, nend = self.counts
        v = self.views_offset
        return render(
            b,
            [
                (v, v + 1, u(b[v] + 3)),
                (self.type_start, self.type_start, h),
                (self.directory, aend, u(a + len(nodes))),
                (aend + 1, cend, u(c + nw)),
                (cend + 1, nend, u(n + nw)),
                (self.net_end, self.net_end, b"\0" + b"".join(nets)[:-1]),
                (self.port_start, self.port_start, p),
                (self.inst_count, self.inst_count, m),
                (
                    self.inst_count,
                    self.inst_count + len(u(len(self.cells))),
                    u(len(self.cells) + len(nodes)),
                ),
                (self.cell_start, self.cell_start, b"".join(records)),
                (self.reverse_start, self.reverse_start, bytes(3)),
                (self.reverse_start, len(b) - 5, netrows(table)),
            ],
            relocate,
        )
