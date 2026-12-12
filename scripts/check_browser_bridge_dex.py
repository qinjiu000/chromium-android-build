#!/usr/bin/env python3
"""Post-R8 dex gate: BrowserBridge must be DEFINED (class_defs) under its
original name with the six static methods C++ looks up by string.
Exit 1 loudly on any failure. --spec JSON override exists ONLY to self-test
the gate against a known-kept control class; pipeline runs with no override."""
import zipfile, struct, json, sys, argparse

def uleb(data, off):
    r = 0; s = 0
    while True:
        b = data[off]; off += 1
        r |= (b & 0x7f) << s
        if not (b & 0x80): return r, off
        s += 7

def parse_dex(data):
    if data[:4] != b"dex\n":  # explicit, not assert: must hold under -O too
        raise ValueError(f"not a dex file: {data[:8]!r}")
    u32 = lambda o: struct.unpack_from("<I", data, o)[0]
    hdr = dict(version=data[4:8].decode("latin1"), file_size=u32(32),
               header_size=u32(36), endian=hex(u32(40)),
               string_ids_size=u32(56), string_ids_off=u32(60),
               type_ids_size=u32(64), type_ids_off=u32(68),
               proto_ids_size=u32(72), proto_ids_off=u32(76),
               field_ids_size=u32(80), field_ids_off=u32(84),
               method_ids_size=u32(88), method_ids_off=u32(92),
               class_defs_size=u32(96), class_defs_off=u32(100))
    if hdr["file_size"] != len(data):
        raise ValueError(f'dex file_size {hdr["file_size"]} != actual {len(data)}')
    strings = []
    for i in range(hdr["string_ids_size"]):
        off = u32(hdr["string_ids_off"] + 4 * i)
        _n, p = uleb(data, off)  # utf16 length
        end = data.index(b"\x00", p)
        # MUTF-8: decode leniently; identifiers we care about are ASCII
        strings.append(data[p:end].decode("utf-8", "replace"))
    types = [strings[u32(hdr["type_ids_off"] + 4 * i)]
             for i in range(hdr["type_ids_size"])]
    def type_list(off):
        if off == 0: return []
        n = u32(off)
        return [types[struct.unpack_from("<H", data, off + 4 + 2 * i)[0]]
                for i in range(n)]
    protos = []
    for i in range(hdr["proto_ids_size"]):
        o = hdr["proto_ids_off"] + 12 * i
        _shorty, ret, params_off = struct.unpack_from("<III", data, o)
        protos.append("(" + "".join(type_list(params_off)) + ")" + types[ret])
    methods = []  # method_id table: (class_desc, proto, name)
    for i in range(hdr["method_ids_size"]):
        o = hdr["method_ids_off"] + 8 * i
        cls, proto, name = struct.unpack_from("<HHI", data, o)
        methods.append((types[cls], protos[proto], strings[name]))
    classes = {}   # desc -> {access, superclass, source, defined_methods:[...]}
    for i in range(hdr["class_defs_size"]):
        o = hdr["class_defs_off"] + 32 * i
        (cls, access, sup, _ifc, src, _ann, data_off, _sv) = \
            struct.unpack_from("<IIIIIIII", data, o)
        desc = types[cls]
        defined = []
        if data_off:
            p = data_off
            sf, p = uleb(data, p); inf, p = uleb(data, p)
            dm, p = uleb(data, p); vm, p = uleb(data, p)
            for _ in range(sf + inf):
                _d, p = uleb(data, p); _a, p = uleb(data, p)
            for kind, count in (("direct", dm), ("virtual", vm)):
                idx = 0
                for _ in range(count):
                    d, p = uleb(data, p); idx += d
                    acc, p = uleb(data, p); code, p = uleb(data, p)
                    c, proto, name = methods[idx]
                    defined.append(dict(kind=kind, method_idx=idx, decl_class=c,
                                        name=name, proto=proto, access=hex(acc),
                                        has_code=bool(code), code_off=code))
        if desc in classes:
            raise ValueError(f"duplicate class_def for {desc}")
        for m in defined:
            if m["code_off"] >= len(data):
                raise ValueError(f"code_off out of bounds: {desc}.{m['name']}")
        classes[desc] = dict(access=hex(access),
                             superclass=types[sup] if sup != 0xFFFFFFFF else None,
                             source=strings[src] if src != 0xFFFFFFFF else None,
                             defined_methods=defined)
    return hdr, strings, types, methods, classes


DEFAULT = {"class": "Lorg/chromium/chrome/browser/cpython/BrowserBridge;",
  "methods": [["listTabs","()Ljava/lang/String;"],["currentTab","()Ljava/lang/String;"],
   ["openTab","(Ljava/lang/String;)I"],["closeTab","(I)Z"],
   ["navigate","(ILjava/lang/String;)Z"],
   ["evalJs","(ILjava/lang/String;)Ljava/lang/String;"]],
  "require_static": True}
# Deliberately no public-access check: the @UsedByReflection keep rule has
# allowaccessmodification, and JNI GetStaticMethodID ignores access control,
# so requiring ACC_PUBLIC could false-fail a working build.
ap=argparse.ArgumentParser(); ap.add_argument("apk"); ap.add_argument("--spec")
a=ap.parse_args()
spec=json.load(open(a.spec)) if a.spec else DEFAULT
found=[]
with zipfile.ZipFile(a.apk) as z:
    dex_names=[n for n in z.namelist() if n.endswith(".dex") and not n.startswith("assets/")]
    if not dex_names:
        print("FAIL: no non-assets dex in APK"); sys.exit(1)
    for name in dex_names:
        _h,_s,_t,_m,classes=parse_dex(z.read(name))
        if spec["class"] in classes: found.append((name,classes[spec["class"]]))
if len(found)!=1:
    print(f"FAIL: {spec['class']} defined in {len(found)} dex(es), expected 1"); sys.exit(1)
dex,cls=found[0]
defined={}
for m in cls["defined_methods"]:
    key=(m["name"],m["proto"])
    if key in defined:
        print(f"FAIL: duplicate defined method {key}"); sys.exit(1)
    defined[key]=m
bad=[]
for name,proto in spec["methods"]:
    m=defined.get((name,proto))
    if m is None: bad.append(f"missing {name} {proto}")
    elif spec.get("require_static") and not (int(m["access"],16) & 0x8):
        bad.append(f"not static {name} access={m['access']}")
    elif not m["has_code"]: bad.append(f"no code {name}")
    elif m["decl_class"] != spec["class"]:
        bad.append(f"{name} declared by {m['decl_class']}, not {spec['class']}")
if bad:
    print("FAIL:", "; ".join(bad)); sys.exit(1)
print(f"PASS: {spec['class']} in {dex} with {len(spec['methods'])} required methods")
