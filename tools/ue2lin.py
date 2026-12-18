#!/usr/bin/env python3
"""ue2lin.py: rebuild the packages a linear-load stream (.lin) holds, standard library only.

A stream is every byte the Xbox loader read while it loaded a level, in reading order (xlin.py removes its transport
and envelope). Most of it is bytes of packages already on the disc, known in full (a module archive's members, loose
packages: Known); the rest are the packages only the streams hold, which this module cuts back out:

    import ue2lin
    known = ue2lin.Known()
    known.add('System\\\\Core.u', data)                   # every package on the disc, by its archive path
    result = ue2lin.read_stream('System/DM-Antalus.lin', known)
    for pkg in result.packages:                         # uc2xpkg.Package, export.data None where the stream has none
        ...
    merged = ue2lin.merge([result, ...])                # one package per name, exports checked equal across streams

The format profile comes from each package summary (ue2fmt.py). Unreal Championship 2 (version 151) records one
package per stream with no envelope: uc2xpkg.read_lin cuts it. The Unreal Tournament 2003 family (Unreal
Championship, version 119) records every package the level needed: each package's summary and tables twice (the
linker reads them, then reads them again for its quick MD5), and its exports as the loader serialised them
(UnLinker.cpp, UnObj.cpp):

- the level's exports in creation order (ULinkerLoad::LoadAllObjects, then UObject::EndLoad, which does not sort):
  a Level preloads its Model after its own data, a Model preloads its Polys after its Polys reference;
- the other packages' exports only as the loaded objects referred to them, found here by their data;
- lazy arrays (TLazyArray) as an i32 SeekPos, the offset in the package file after the array, and the array only
  where the loader read it: a static mesh's RawTriangles never, a texture's mips below its LOD never;
- reads of the known packages between and inside them, with the loader's re-reads (a script token read twice).

A rebuilt export keeps its bytes; an array the stream skipped becomes an empty one, and every lazy array's SeekPos is
written relative to the export's start (Export.lazy: uc2xpkg.Package.write makes it absolute). Each export's stream
bytes plus the skipped arrays' bytes must equal its SerialSize, and a level's or a stream's leftovers are counted in
the result: the self-checks of the cut.

  tools/ue2lin.py <archive.umd> <stream.lin>...     the packages each stream holds and what was found of them
"""
import bisect
import itertools
import struct
import sys

import ue2fmt
import uc2xpkg
import xlin
import xumd
from ue2fmt import FormatError, Reader, pack_index
from uc2xpkg import Package

TAG = struct.pack('<I', ue2fmt.TAG)
RF_LoadRuntime = uc2xpkg.RF_LoadRuntime
# Classes whose exports are only tags (no native data), as far as the cut needs to know: everything not listed.
NATIVE = {
    'Model', 'Polys', 'Level', 'StaticMesh', 'StaticMeshInstance', 'Texture', 'Cubemap', 'Palette', 'Font',
    'TerrainInfo', 'TerrainSector', 'TerrainPrimitive', 'FluidSurfacePrimitive', 'ConvexVolume', 'Sound',
    'ProceduralSound', 'SoundGroup', 'MaterialSequence', 'SkeletalMesh', 'MeshAnimation', 'VertMesh', 'Animation',
    'TextBuffer', 'KMeshProps',
}
TEXTURES = ('Texture', 'Cubemap')
STATICMESH_VERSION = 13      # the InternalVersion Unreal Championship's static meshes store after RawTriangles


def common(a, ai, b, bi, limit):
    """Length of the common run of a[ai:] and b[bi:], at most limit."""
    n = min(limit, len(a) - ai, len(b) - bi)
    if n <= 0:
        return 0
    if a[ai:ai + n] == b[bi:bi + n]:
        return n
    lo, hi = 0, n
    while hi - lo > 64:
        mid = (lo + hi) // 2
        if a[ai:ai + mid] == b[bi:bi + mid]:
            lo = mid
        else:
            hi = mid
    while lo < hi and a[ai + lo] == b[bi + lo]:
        lo += 1
    return lo


# ---------------------------------------------------------------------------------------------------------------
# Known bytes
# ---------------------------------------------------------------------------------------------------------------
class Known:
    """The packages already on the disc (a container's members, loose packages): a stream's reads from them are
    runs of their bytes. Reads are matched export by export (an export read whole, or suspended by a nested
    preload and resumed, with lazy arrays skipped and bytes re-read), or anywhere in a package (a lazy array loaded
    later) through a window index."""

    K = 12              # bytes of an export's start in the start index
    WINDOW = 32         # bytes of a window, one window every STRIDE bytes of each package
    STRIDE = 128

    def __init__(self):
        self.packages = {}      # name -> (data, Package)
        self.guids = {}         # summary GUID -> name
        self.starts = {}
        self.tails = {}
        self.windows = {}
        self.types = Types()
        self._family_of = {}
        self._families = {}

    def add(self, name, data):
        """A package file of the disc (anything else is ignored)."""
        if data[:4] != TAG:
            return
        try:
            pkg = Package.parse(data)
        except (FormatError, UnicodeDecodeError, struct.error):
            return
        for k, e in enumerate(pkg.exports):
            e.index = k
        self.packages[name] = (data, pkg)
        self.guids[pkg.guid] = name
        self.types.add(pkg)
        for k, e in enumerate(pkg.exports):
            if e.size >= self.K:
                self.starts.setdefault(data[e.offset:e.offset + self.K], []).append((name, k))
            # an export whose first bytes were read before a nested preload: the rest starts a few bytes in
            for skip in range(1, 13):
                if e.size - skip >= 8:
                    key = data[e.offset + skip:e.offset + skip + 8]
                    if len(set(key)) >= (5 if e.size > 32 else 3):
                        self.tails.setdefault(key, []).append((name, k, skip))
        for o in range(0, len(data) - self.WINDOW, self.STRIDE):
            w = data[o:o + self.WINDOW]
            if len(set(w)) >= 12:
                self.windows.setdefault(w, (name, o))

    def family(self, name, k):
        """The class an export of a script package belongs to (itself when it is one, else its outermost class)
        and that class's exports by their first four bytes, larger ones first: (class index, {bytes: [index]});
        or None."""
        key = (name, k)
        if key not in self._family_of:
            data, pkg = self.packages[name]
            cls = None
            ref = k + 1
            while ref > 0:
                if pkg.export_class(ref - 1) == 'Class':
                    cls = ref - 1
                ref = pkg.exports[ref - 1].pkg
            self._family_of[key] = cls
            if cls is not None and (name, cls) not in self._families:
                members = [cls]
                for j, e in enumerate(pkg.exports):
                    ref = e.pkg
                    while ref > 0 and ref - 1 != cls:
                        ref = pkg.exports[ref - 1].pkg
                    if ref > 0 and e.size:
                        members.append(j)
                index = {}
                for j in sorted(members, key=lambda j: -pkg.exports[j].size):
                    e = pkg.exports[j]
                    if e.size >= 4:
                        index.setdefault(data[e.offset:e.offset + 4], []).append(j)
                self._families[(name, cls)] = index
        cls = self._family_of[key]
        return None if cls is None else (cls, self._families[(name, cls)])

    def contains(self, chunk):
        return any(data.find(chunk) >= 0 for data, _ in self.packages.values())

    def header(self, name):
        """The bytes a linker reads first from a package: summary and names, then imports and exports."""
        data, pkg = self.packages[name]
        r = Reader(data)
        ue2fmt.read_summary(r)
        return data, r.p


class Types:
    """What the tags of an object need from its class to be walked for object references: the class hierarchy
    and the element kind of every array property (UArrayProperty's Inner), from the script packages."""

    BINARY = {'vector': 12, 'rotator': 12, 'color': 4}     # structs serialised as binary inside tags
    SIZES = {'ByteProperty': 1, 'IntProperty': 4, 'FloatProperty': 4}

    PROPERTIES = {'ByteProperty', 'IntProperty', 'BoolProperty', 'FloatProperty', 'ObjectProperty',
                  'ClassProperty', 'NameProperty', 'StrProperty', 'StructProperty', 'ArrayProperty',
                  'FixedArrayProperty', 'DelegateProperty', 'MapProperty', 'PointerProperty'}
    SKIPPED = 0x1000 | 0x2000   # CPF_Native, CPF_Transient: not in a package's data (ShouldSerializeValue)

    def __init__(self):
        self.supers = {}        # class name (lower case) -> super class name (lower case)
        self.arrays = {}        # (class or struct name, property name) lower case -> (inner kind, struct name or None)
        self.props = {}         # class name (lower case) -> its own properties' names (lower case)
        # binary struct values: 'outer.struct' (lower case) -> (super struct or None, [field]) and
        # (class, property) lower case -> field; a field is (kind, ArrayDim, flags, struct, inner field, count)
        self.structs = {}
        self.fields = {}
        # UStaticMesh's properties are made in C++ (StaticConstructor; AddCppProperty puts each first)
        self.structs['staticmesh.staticmeshmaterial'] = (None, [('BoolProperty', 1, 0, None, None, 0),
                                                                ('ObjectProperty', 1, 0, None, None, 0)])
        self.fields[('staticmesh', 'materials')] = (
            'ArrayProperty', 1, 0, None, ('StructProperty', 1, 0, 'staticmesh.staticmeshmaterial', None, 0), 0)
        self.props['staticmesh'] = {'materials', 'usesimplelinecollision', 'usesimpleboxcollision',
                                    'usesimplekarmacollision', 'usevertexcolor'}

    def add(self, pkg):
        exports = pkg.exports
        inner = {}
        for i, e in enumerate(exports):
            if e.pkg > 0:
                inner.setdefault(e.pkg - 1, i)
        for i, e in enumerate(exports):
            cls = pkg.export_class(i)
            if cls == 'Class' and e.sup:
                self.supers[pkg.name(e.name).lower()] = pkg.ref_path(e.sup).rsplit('.', 1)[-1].lower()
            if cls.endswith('Property') and e.pkg > 0 and pkg.export_class(e.pkg - 1) == 'Class':
                self.props.setdefault(pkg.name(exports[e.pkg - 1].name).lower(), set()).add(
                    pkg.name(e.name).lower())
            if cls == 'ArrayProperty' and e.pkg > 0 and i in inner:
                j = inner[i]
                kind = pkg.export_class(j)
                struct_name = None
                if kind == 'StructProperty':
                    struct_name = self._struct_of(pkg, j)
                owner = pkg.name(exports[e.pkg - 1].name).lower()
                self.arrays[(owner, pkg.name(e.name).lower())] = (kind, struct_name)
        if getattr(pkg.profile, 'binary_structs', False):
            self._layouts(pkg)

    @staticmethod
    def _key(pkg, ref):
        """'outer.name' (lower case) of a struct reference."""
        return '.'.join(pkg.ref_path(ref).lower().split('.')[-2:])

    def _layouts(self, pkg):
        """The serialised fields of the package's structs and class properties, for walking binary struct
        values: UField (super, next), UStruct (script text, children), UProperty (ArrayDim, flags, category,
        RepOffset with CPF_Net, comment with CPF_CommentString) and the property's own references."""
        prof = pkg.profile
        exports = pkg.exports

        def ufield(j):
            e = exports[j]
            r = Reader(e.data, uc2xpkg.object_head_end(e.data, e.flags, pkg))
            sup = prof.read_index(r)
            return r, sup, prof.read_index(r)

        def field(j, depth=0):
            kind = pkg.export_class(j)
            r, _, nxt = ufield(j)
            dim = r.u16() if prof.short_names else r.i32()
            flags = r.u32() & 0x7FFFFFFF
            r.index()
            if flags & 0x20:
                r.u16()
            if flags & 0x02000000:
                n = r.index()
                r.take(n if n >= 0 else -2 * n)
            struct_key = inner = None
            count = 0
            if kind == 'StructProperty':
                struct_key = self._key(pkg, prof.read_index(r))
            elif kind in ('ArrayProperty', 'FixedArrayProperty'):
                ref = prof.read_index(r)
                if not 0 < ref <= len(exports) or depth > 4:
                    raise FormatError('array property without its inner property')
                inner = field(ref - 1, depth + 1)[0]
                if kind == 'FixedArrayProperty':
                    count = r.i32()
            return (kind, dim, flags, struct_key, inner, count, pkg.name(exports[j].name).lower()), nxt

        for j, e in enumerate(exports):
            cls = pkg.export_class(j)
            try:
                if cls in self.PROPERTIES and e.pkg > 0 and pkg.export_class(e.pkg - 1) == 'Class':
                    owner = pkg.name(exports[e.pkg - 1].name).lower()
                    self.fields[(owner, pkg.name(e.name).lower())] = field(j)[0]
                elif cls == 'Struct':
                    r, sup, _ = ufield(j)
                    prof.read_index(r)
                    c = prof.read_index(r)
                    out = []
                    for _ in range(4096):
                        if not 0 < c <= len(exports):
                            break
                        if pkg.export_class(c - 1) in self.PROPERTIES:
                            f, c = field(c - 1)
                            out.append(f)
                        else:
                            c = ufield(c - 1)[2]
                    self.structs[self._key(pkg, j + 1)] = (self._key(pkg, sup) if sup else None, out)
            except (FormatError, IndexError, struct.error):
                continue

    def field(self, cls, prop):
        """The field of property prop (lower case) of class cls or its supers, or None."""
        for _ in range(64):
            if cls is None:
                return None
            got = self.fields.get((cls, prop))
            if got is not None:
                return got
            cls = self.supers.get(cls)
        return None

    def walk_struct(self, key, r, prof, out, depth=0):
        """A binary struct value (UStruct::SerializeBin: its own fields along Children, then its super's) read
        from r; the object references in it appended to out. FormatError when the layout is not known."""
        if depth > 8:
            raise FormatError('structs nested too deep')
        for _ in range(16):
            if key is None:
                return
            got = self.structs.get(key)
            if got is None:
                raise FormatError('struct %s not known' % key)
            key, fields = got
            for f in fields:
                if f[2] & self.SKIPPED:
                    continue
                for _ in range(f[1]):
                    self.walk_item(f, r, prof, out, depth)

    def named_refs(self, key, r, prof, names):
        """The references of a binary struct value's own fields (and its supers') named in names, read from r:
        [(field name, reference)]. FormatError when the layout is not known."""
        got = []
        for _ in range(16):
            if key is None:
                return got
            entry = self.structs.get(key)
            if entry is None:
                raise FormatError('struct %s not known' % key)
            key, fields = entry
            for f in fields:
                if f[2] & self.SKIPPED:
                    continue
                for _ in range(f[1]):
                    if f[0] == 'ObjectProperty' and len(f) > 6 and f[6] in names:
                        got.append((f[6], prof.read_index(r)))
                    else:
                        self.walk_item(f, r, prof, [], 0)
        return got

    def walk_item(self, f, r, prof, out, depth):
        kind = f[0]
        if kind in ('ByteProperty', 'BoolProperty'):
            r.take(1)
        elif kind in ('IntProperty', 'FloatProperty', 'PointerProperty'):
            r.take(4)
        elif kind == 'NameProperty':
            r.index()
        elif kind == 'StrProperty':
            n = r.index()
            r.take(n if n >= 0 else -2 * n)
        elif kind in ('ObjectProperty', 'ClassProperty'):
            out.append(prof.read_index(r))
        elif kind == 'DelegateProperty':
            out.append(prof.read_index(r))
            r.index()
        elif kind == 'StructProperty':
            self.walk_struct(f[3], r, prof, out, depth + 1)
        elif kind == 'ArrayProperty':
            for _ in range(r.index()):
                self.walk_item(f[4], r, prof, out, depth)
        elif kind == 'FixedArrayProperty':
            for _ in range(f[5]):
                self.walk_item(f[4], r, prof, out, depth)
        else:
            raise FormatError('%s in a binary struct' % kind)

    @staticmethod
    def _struct_of(pkg, j):
        """The struct of a StructProperty export: UField (super, next), u16 ArrayDim, u32 flags, the category,
        the u16 RepOffset of a replicated property (CPF_Net), then the struct."""
        e = pkg.exports[j]
        try:
            r = Reader(e.data, uc2xpkg.object_head_end(e.data, e.flags, pkg))
            r.index()
            r.index()
            r.u16()
            flags = r.u32()
            r.index()
            if flags & 0x20:
                r.u16()
            return pkg.ref_path(r.index()).rsplit('.', 1)[-1].lower()
        except (FormatError, IndexError):
            return None

    def has(self, cls, prop):
        """Whether class cls (lower case) or one of its supers has property prop (lower case); None when the
        script packages do not define the class."""
        if cls not in self.props and cls not in self.supers:
            return None
        seen = 0
        while cls and seen < 64:
            if prop in self.props.get(cls, ()):
                return True
            cls = self.supers.get(cls)
            seen += 1
        return False

    def array(self, owner, prop):
        """(inner kind, struct name) of an array property of class or struct owner (its supers searched too)."""
        seen = 0
        while owner and seen < 64:
            got = self.arrays.get((owner, prop))
            if got is not None:
                return got
            owner = self.supers.get(owner)
            seen += 1
        return None


def tag_refs(pkg, types, cls, data, pos, end, out):
    """The object references among the tags at data[pos:end] of an object of class cls, in reading order, appended
    to out: object properties, arrays of objects, and the references in binary struct values (and arrays of
    them) whose layout the script packages give and whose walk ends at the tag's end. Returns the end of the
    tags."""
    prof = pkg.profile
    none = pkg.none_index()
    binary = getattr(prof, 'binary_structs', False) and types is not None
    r = Reader(data, pos, end)
    while True:
        t = prof.tag(r, pkg, none)
        if t.last:
            return r.p
        if t.type == ue2fmt.BOOL:
            continue
        v = Reader(data, t.value_at, t.end)
        r.take(t.size)
        if t.type in (ue2fmt.OBJECT, ue2fmt.CLASS):
            out.append(prof.read_index(v))
        elif binary and t.type in (ue2fmt.STRUCT, ue2fmt.ARRAY) and \
                types.field(cls, t.name(pkg).lower()) is not None:
            f = types.field(cls, t.name(pkg).lower())
            if t.type == ue2fmt.STRUCT and f[0] != 'StructProperty' or \
                    t.type == ue2fmt.ARRAY and f[0] != 'ArrayProperty' or \
                    f[0] == 'StructProperty' and f[3] in ('object.vector', 'object.rotator', 'object.color'):
                continue
            got = []
            try:
                if f[0] == 'StructProperty':
                    types.walk_struct(f[3], v, prof, got)
                else:
                    types.walk_item(f, v, prof, got, 0)
            except FormatError:
                continue
            if v.p == t.end:
                out.extend(got)
        elif t.type == ue2fmt.ARRAY and types is not None:
            # struct values are binary (UStruct::SerializeBin): arrays of them are passed over, like struct tags
            kind = types.array(cls, t.name(pkg).lower())
            if kind is None or kind[0] == 'StructProperty':
                continue
            kind = kind[0]
            try:
                for _ in range(v.index()):
                    if kind in ('ObjectProperty', 'ClassProperty'):
                        out.append(prof.read_index(v))
                    elif kind in Types.SIZES:
                        v.take(Types.SIZES[kind])
                    elif kind == 'NameProperty':
                        v.index()
                    elif kind == 'StrProperty':
                        n = v.index()
                        v.take(n if n >= 0 else -2 * n)
                    else:
                        break
            except FormatError:
                pass


def level_refs(pkg, data, flags):
    """What ULevel::Serialize refers to: ULevelBase's actors (count, max, the actors) and URL, then the Model,
    ApproxTime, FirstDeleted and the text blocks."""
    prof = pkg.profile
    r = Reader(data, uc2xpkg.object_head_end(data, flags, pkg))
    n = r.count()
    r.i32()
    out = [prof.read_index(r) for _ in range(n)]
    for _ in range(4):
        _skip_fstring(r, pkg)
    for _ in range(prof.read_index(r) if prof.family == 'ue2-ut' else r.count()):
        _skip_fstring(r, pkg)
    r.i32()
    r.i32()
    model = prof.read_index(r)
    out.append(model)
    try:
        r.take(4)
        out.append(prof.read_index(r))
        for _ in range(16):
            out.append(prof.read_index(r))
    except FormatError:
        pass
    return out, model


class Matcher:
    """Consumes a stream's reads from known packages (Known), keeping the exports a nested preload suspended."""

    def __init__(self, known, d):
        self.known, self.d = known, d
        self.open = []          # [name, data, member position, export start, export end]
        self._next = self._keys = None   # the open exports' next bytes, for resume()
        self._family_keys = None
        self.bytes = 0
        self.families = []      # (package, class export) of the script classes being read, latest last
        self.searched = 0       # the window search has looked at every stream position below this
        self.hit = None         # (stream position, member data, member position) of the next window run

    def _follow(self, p, item):
        """Advance through one open export from stream position p: (new p, whether it is finished)."""
        name, b, m, start, end = item
        d = self.d
        while True:
            n = common(d, p, b, m, end - m)
            p += n
            m += n
            self.bytes += n
            if m >= end:
                item[2] = m
                return p, True
            jump = self._jump(p, b, m, start, end)
            if jump is None:
                item[2] = m
                return p, False
            p, m = jump

    def _jump(self, p, b, m, start, end):
        """At a mismatch: a re-read of the last bytes (the stream repeats them, a script token read twice), or a
        lazy array the loader skipped (an i32 SeekPos just behind, the stream going on at its target).
        (stream position, member position) or None."""
        d = self.d
        if m > start and d[p] == b[m - 1]:
            return p + 1, m
        for k in (2, 3, 4):
            if m - k >= start and d[p:p + k] == b[m - k:m] and common(d, p + k, b, m, 4) >= min(2, end - m):
                return p + k, m
        best = None
        for back in range(4, 12):
            at = m - back
            if at < start:
                break
            v, = struct.unpack_from('<i', b, at)
            if at + 4 < v <= end:
                q = p - (back - 4)
                n = common(d, q, b, v, 64)
                if n >= min(8, end - v) and (best is None or n > best[0]):
                    best = (n, q, v)
        return None if best is None else (best[1], best[2])

    def resume(self, p):
        """Stream position after continuing a suspended export at p (innermost first), or p."""
        key = self.d[p:p + 8]
        if self._next is None or len(self._next) != len(self.open) or any(
                a is not b or a[2] != m for a, (b, m) in zip(self.open, self._next)):
            self._next = [(item, item[2]) for item in self.open]
            self._keys = {}
            for item in self.open:
                b, m = item[1], item[2]
                self._keys.setdefault(b[m:m + 4], None)
                self._keys.setdefault(b[m - 1:m + 3] if m > item[3] else b'', None)
        if key[:4] not in self._keys and key[1:5] not in self._keys:
            return p
        for k in range(len(self.open) - 1, -1, -1):
            item = self.open[k]
            left = item[4] - item[2]
            if len(set(key)) < 4 and left > 8:
                continue
            at = p
            if item[1][item[2]:item[2] + min(8, left)] != key[:left]:
                # the resumed read can start with the last byte read again
                if item[2] <= item[3] or self.d[p] != item[1][item[2] - 1] or \
                        item[1][item[2]:item[2] + 8] != self.d[p + 1:p + 1 + min(8, left)]:
                    continue
                at = p + 1
            q, done = self._follow(at, item)
            if done:
                del self.open[k]
            return q
        return p

    def start(self, p):
        """Stream position after an export that starts at p (its first K bytes), or p."""
        cands = self.known.starts.get(self.d[p:p + Known.K])
        if not cands:
            return p
        best = None
        for name, k in cands:
            b, pkg = self.known.packages[name]
            e = pkg.exports[k]
            n = common(self.d, p, b, e.offset, e.size)
            if best is None or n > best[0]:
                best = (n, name, b, e)
        n, name, b, e = best
        if n < min(Known.K, e.size) or n < e.size and len(set(self.d[p:p + Known.K])) < 6:
            return p
        return self._take(p, name, b, e, e.offset)

    def _take(self, p, name, b, e, at):
        """Follow export e of package name from member position at, from stream position p; a script class's
        exports become candidates (family)."""
        pkg = self.known.packages[name][1]
        k = e.index
        fam = self.known.family(name, k)
        if fam is not None:
            key = (name, fam[0])
            if key in self.families:
                self.families.remove(key)
            self.families.append(key)
            del self.families[:-8]
        item = [name, b, at, e.offset, e.offset + e.size]
        q, done = self._follow(p, item)
        if not done:
            self.open.append(item)
            del self.open[:-64]
        return q

    def family(self, p):
        """Stream position after an export of a script class being loaded (one whose other exports were just
        read), matched whole however small, or p."""
        d = self.d
        if self._family_keys is None or self._family_keys[0] != self.families:
            keys = set()
            for name, cls in self.families:
                keys.update(self.known._families[(name, cls)])
            self._family_keys = (list(self.families), keys)
        key = d[p:p + 4]
        if key not in self._family_keys[1]:
            return p
        for name, cls in reversed(self.families):
            b, pkg = self.known.packages[name]
            for j in self.known._families[(name, cls)].get(key, ()):
                e = pkg.exports[j]
                if d[p:p + e.size] == b[e.offset:e.offset + e.size]:
                    self.bytes += e.size
                    return p + e.size
        return p

    def tail(self, p):
        """Stream position after the rest of an export whose first bytes were read before (a nested preload came
        between), or p: the rest must run to the export's end or 16 bytes."""
        cands = self.known.tails.get(self.d[p:p + 8])
        if not cands:
            return p
        best = None
        for name, k, skip in cands:
            b, pkg = self.known.packages[name]
            e = pkg.exports[k]
            n = common(self.d, p, b, e.offset + skip, e.size - skip)
            whole = n == e.size - skip
            if (whole or n >= 16 and e.size > 32) and (best is None or n > best[0]):
                best = (n, name, b, e, skip)
        if best is None:
            return p
        n, name, b, e, skip = best
        return self._take(p, name, b, e, e.offset + skip)

    def window(self, p, limit):
        """Stream position after a run of known bytes found by window that starts at p, or p. The positions
        searched are remembered, so a stream is searched once."""
        d, W = self.d, Known.WINDOW
        if self.hit is not None and self.hit[0] < p:
            self.hit = None
        if self.hit is None and d[p:p + W] in self.known.windows:
            self.searched = min(self.searched, p)
        if self.hit is None:
            for q in range(max(p, self.searched), min(limit, p + Known.STRIDE)):
                found = self.known.windows.get(d[q:q + W])
                if found is None:
                    continue
                name, o = found
                b, _ = self.known.packages[name]
                back = 0
                while q - back > p and o - back > 0 and d[q - back - 1] == b[o - back - 1]:
                    back += 1
                self.hit = (q - back, b, o - back)
                break
            self.searched = max(self.searched, min(limit, p + Known.STRIDE))
        if self.hit is None or self.hit[0] != p:
            return p
        _, b, o = self.hit
        self.hit = None
        n = common(d, p, b, o, len(b) - o)
        self.bytes += n
        return p + n

    def state(self):
        return ([list(item) for item in self.open], list(self.families), self.searched, self.hit, self.bytes)

    def restore(self, state):
        self.open = [list(item) for item in state[0]]
        self.families = list(state[1])
        self.searched, self.hit, self.bytes = state[2], state[3], state[4]

    def long_run(self, p, n=32):
        """Whether at least n known bytes surely start at p: a suspended export going on, an export starting, or a
        window of a package. Nothing changes."""
        d = self.d
        key = d[p:p + 8]
        for item in self.open:
            if item[4] - item[2] >= n and item[1][item[2]:item[2] + 8] == key and \
                    common(d, p, item[1], item[2], n) >= n:
                return True
        for name, k in self.known.starts.get(d[p:p + Known.K], ()):
            b, pkg = self.known.packages[name]
            e = pkg.exports[k]
            if common(d, p, b, e.offset, min(n, e.size)) >= min(n, e.size) and e.size >= Known.K:
                return True
        return d[p:p + Known.WINDOW] in self.known.windows

    def consume(self, p, limit):
        """Stream position after the known reads at p (resumed, started or found by window), or p."""
        q = self.resume(p)
        if q == p:
            q = self.start(p)
        if q == p:
            q = self.tail(p)
        if q == p:
            q = self.family(p)
        if q == p:
            q = self.window(p, limit)
        return q

    def suspended(self, n):
        """Drops the suspended exports beyond the n innermost (a resume that never came)."""
        del self.open[:-n]


# ---------------------------------------------------------------------------------------------------------------
# Package headers in a stream
# ---------------------------------------------------------------------------------------------------------------
class Header:
    """A package's summary and tables as a stream holds them: pkg (uc2xpkg.Package, no export data), start and end
    of the recorded copies, the file offset of its first export data (the end of its names)."""

    def __init__(self, pkg, start, end, copies, names_end):
        self.pkg, self.start, self.end, self.copies, self.names_end = pkg, start, end, copies, names_end


def read_header(d, at):
    """The package header at d[at] (summary, names, imports, exports read in a row), or None."""
    try:
        r = Reader(d, at)
        ver, lic, flags, counts, guid, gens = ue2fmt.read_summary(r)
        nc, no, ec, eo, ic, io = counts
        if not (0 < nc < 200000 and 0 <= ec < 200000 and 0 <= ic < 200000 and r.p - at == no):
            return None
        pkg = Package()
        pkg.version, pkg.licensee, pkg.flags, pkg.guid, pkg.gens = ver, lic, flags, guid, gens
        pkg._read_names(r, nc)
        names_end = r.p - at
        pkg._read_imports(r, ic)
        pkg._read_exports(r, ec)
    except (FormatError, UnicodeDecodeError, struct.error, ValueError):
        return None
    for e in pkg.exports:
        e.data = None
    one = r.p - at
    copies = 1
    # the quick MD5 reads the summary and names, then the imports and exports, again
    if pkg.profile.family == 'ue2-ut' and d[r.p:r.p + one] == d[at:at + one]:
        copies = 2
    return Header(pkg, at, at + copies * one, copies, names_end)


def find_headers(d, start, end):
    """Every package header in d[start:end] (positions of the package tag whose tables parse)."""
    out = []
    at = d.find(TAG, start, end)
    while at >= 0:
        h = read_header(d, at)
        if h is not None:
            out.append(h)
            at = d.find(TAG, h.end, end)
        else:
            at = d.find(TAG, at + 1, end)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Exports of the packages only the stream holds
# ---------------------------------------------------------------------------------------------------------------
class Cut:
    """An export cut from the stream: its rebuilt data, the lazy fields in it, the stream bytes it took, the bytes
    of the arrays the stream skipped, the objects it refers to that the loader created (for the order the others
    come in)."""

    def __init__(self, data, lazy, taken, skipped, refs=()):
        self.data, self.lazy, self.taken, self.skipped, self.refs = data, lazy, taken, skipped, refs
        self.gaps = []          # (mip, bytes) of a texture's mips the stream skipped at that point
        self.nested = []        # (package, export, Cut) read inside this one's data (a Model's Polys), taken first


def lazy_texture(d, p, head, e):
    """A texture at stream position p (its tags end head bytes in): its mips, those below the LOD skipped (an i32
    SeekPos only), the others read (SeekPos, compact count, bytes), each followed by USize, VSize, UBits, VBits.
    The LOD is the one whose mips account for the export's SerialSize. A Cut or None."""
    r = Reader(d, p + head)
    try:
        n = r.index()
    except FormatError:
        return None
    if not 0 <= n <= 16:
        return None
    mips_at = r.p
    for lod in range(n + 1):
        try:
            r = Reader(d, mips_at)
            out = bytearray(d[p:mips_at])
            lazy = []
            gaps = []
            skipped = 0
            ok = True
            for k in range(n):
                field = r.p
                v = r.i32()
                orig_after = e.offset + (r.p - p) + skipped
                at = len(out)
                lazy.append(at)
                if k < lod:
                    if v - orig_after <= 0:
                        ok = False
                        break
                    skipped += v - orig_after
                    gaps.append((k, v - orig_after))
                    out += b'\0\0\0\0\0'
                else:
                    cnt_at = r.p
                    r.take(r.index())
                    if v != orig_after + (r.p - cnt_at):
                        ok = False
                        break
                    out += d[field:r.p]
                struct.pack_into('<i', out, at, len(out))
                out += r.take(10)
            if ok and (r.p - p) + skipped == e.size:
                c = Cut(bytes(out), lazy, r.p - p, skipped)
                c.gaps = gaps
                return c
        except FormatError:
            continue
    return None


def texture_mips(data, head):
    """[(pixels, the 10 bytes of sizes)] of a texture's data as cut (its tags end at head)."""
    r = Reader(data, head)
    out = []
    for _ in range(r.index()):
        r.i32()
        pixels = r.take(r.index())
        out.append((pixels, r.take(10)))
    return out


def texture_data(data, head, mips):
    """A texture's data from its tags and these mips, each SeekPos relative to the export: (data, lazy positions)."""
    out = bytearray(data[:head])
    out += pack_index(len(mips))
    lazy = []
    for pixels, sizes in mips:
        at = len(out)
        lazy.append(at)
        body = pack_index(len(pixels)) + pixels
        out += struct.pack('<i', at + 4 + len(body)) + body + sizes
    return bytes(out), lazy


def staticmesh_layout(d, at, end, prof):
    """Unreal Championship's UStaticMesh::Serialize after the tags at d[at]: UPrimitive's box and sphere,
    Sections (14 bytes each), BoundingBox, two vectors, VertexStream (24 bytes a vertex), ColorStream, AlphaStream
    (4 bytes), UVStreams (8 bytes a UV, CoordinateIndex), IndexBuffer, WireframeIndexBuffer (2 bytes), each stream
    with its i32 Revision, CollisionModel, CollisionTriangles (72 bytes), CollisionNodes (20 bytes), then the
    RawTriangles SeekPos. Returns (offset of the SeekPos, CollisionModel reference)."""
    r = Reader(d, at, end)
    r.take(41)
    r.take(14 * r.index())
    r.take(25 + 24)
    r.take(24 * r.index())
    r.i32()
    for _ in range(2):
        r.take(4 * r.index())
        r.i32()
    for _ in range(r.index()):
        r.take(8 * r.index())
        r.take(8)
    for _ in range(2):
        r.take(2 * r.index())
        r.i32()
    model = prof.read_index(r)
    r.take(72 * r.index())
    r.take(20 * r.index())
    return r.p, model


def staticmesh_tail(d, at, end, prof):
    """After RawTriangles: InternalVersion, MaxSmoothingAngles (floats), KPhysicsProps. Returns
    (its end, KPhysicsProps reference)."""
    r = Reader(d, at, end)
    if r.i32() != STATICMESH_VERSION:
        raise FormatError('static mesh version')
    r.take(4 * r.index())
    kprops = prof.read_index(r)
    return r.p, kprops


def lazy_staticmesh(d, p, e, pkg, head, limit):
    """A static mesh at stream position p (its tags end head bytes in). Its RawTriangles is a lazy array the
    loader skips: the stream has the SeekPos, the file offset of the tail, and then the tail. A Cut or None."""
    O, S = e.offset, e.size
    prof = pkg.profile
    try:
        k, model = staticmesh_layout(d, p + head, min(limit, p + S), prof)
        v, = struct.unpack_from('<i', d, k)
        rel = k - p
        if not O + rel + 4 <= v <= O + S:
            return None
        end, kprops = staticmesh_tail(d, k + 4, min(limit, k + 4 + O + S - v), prof)
    except (FormatError, struct.error):
        return None
    if end - (k + 4) != O + S - v:
        return None
    skipped = v - (O + rel + 4)
    data = d[p:k] + struct.pack('<i', rel + 5) + b'\0' + d[k + 4:end]
    return Cut(data, [rel], end - p, skipped, (model, kprops))


def model_polys_ref(d, at, end, prof):
    """Unreal Championship's UModel::Serialize after the tags at d[at], up to its Polys reference: UPrimitive's box
    and sphere, Vectors and Points (12 bytes each), Nodes (FBspNode: plane, zone mask, flags, five compact indices,
    the exclusive sphere, zones, vertex count, leaves, section, first vertex, light map), Surfs (FBspSurf: material,
    flags, four compact indices, brush poly, actor, plane, light map scale), Verts (two compact indices),
    NumSharedSides, the zones (actor, connectivity, visibility, last render time). Returns (offset after the
    reference, the reference)."""
    r = Reader(d, at, end)
    idx = prof.read_index
    r.take(41)
    r.take(12 * r.index())
    r.take(12 * r.index())
    for _ in range(r.index()):
        r.take(25)
        for _ in range(7):
            r.index()
        r.take(16 + 3 + 8 + 12)
    for _ in range(r.index()):
        idx(r)
        r.take(4)
        for _ in range(5):
            r.index()
        idx(r)
        r.take(20)
    for _ in range(r.index()):
        r.index()
        r.index()
    r.i32()
    nz = r.i32()
    if not 0 <= nz <= 64:
        raise FormatError('%d zones' % nz)
    for _ in range(nz):
        idx(r)
        r.take(20)
    ref = idx(r)
    return r.p, ref


def model_brush_poly(d, at, end, prof):
    """The highest brush poly (FBspSurf::iBrushPoly) of a Model's surfaces, after its tags at d[at]; -1 when
    none names one."""
    r = Reader(d, at, end)
    idx = prof.read_index
    r.take(41)
    r.take(12 * r.index())
    r.take(12 * r.index())
    for _ in range(r.index()):
        r.take(25)
        for _ in range(7):
            r.index()
        r.take(16 + 3 + 8 + 12)
    top = -1
    for _ in range(r.index()):
        idx(r)
        r.take(4)
        for _ in range(4):
            r.index()
        top = max(top, r.index())
        idx(r)
        r.take(20)
    return top


def model_tail_end(d, at, end, prof):
    """Unreal Championship's UModel::Serialize after the Polys reference at d[at]: Bounds (25 bytes each),
    LeafHulls (4), Leaves (three compact indices, VisibleZones), Lights, RootOutside, Linked, Sections
    (FBspSection: vertices of 40 bytes, revision, material, node count, flags, light map), then LightMaps. Its end
    when LightMaps and LightMapTextures are empty, False when they are not (not walked), None when the data is not
    a Model's."""
    try:
        r = Reader(d, at, end)
        r.take(25 * r.index())
        r.take(4 * r.index())
        for _ in range(r.index()):
            r.index()
            r.index()
            r.index()
            r.take(8)
        for _ in range(r.index()):
            prof.read_index(r)
        r.take(8)
        for _ in range(r.index()):
            r.take(40 * r.index())
            r.i32()
            prof.read_index(r)
            r.take(12)
        if r.index() or r.index():
            return False
        return r.p
    except FormatError:
        return None


def lazy_bytes(data, offset, skip=()):
    """The lazy byte arrays (TLazyArray<BYTE>: light maps, mips, sound data) in an export's data read whole, whose
    data offset in the package file was offset: an i32 SeekPos, then a compact count and that many bytes, the SeekPos
    being the file offset of their end. Each SeekPos is made relative to the export's start; returns (data, their
    positions). skip: positions already known."""
    out = bytearray(data)
    found = []
    k = 0
    n = len(data) - 5
    known = set(skip)
    while k < n:
        if k in known:
            k += 4
            continue
        v = struct.unpack_from('<i', data, k)[0] - offset
        if k + 5 <= v <= len(data):
            try:
                r = Reader(data, k + 4)
                count = r.index()
            except FormatError:
                count = -1
            if count >= 0 and r.p + count == v:
                struct.pack_into('<i', out, k, v)
                found.append(k)
                k = v
                continue
        k += 1
    return bytes(out), found


def staticmeshinstance_end(d, at, end, prof):
    """UStaticMeshInstance::Serialize after the tags at d[at]: the ColorStream (colours, revision), the Lights
    (light actor, visibility bits, one per vertex of the colour stream, applied). Its end, or None."""
    try:
        r = Reader(d, at, end)
        n = r.index()
        r.take(4 * n)
        r.i32()
        for _ in range(r.index()):
            if prof.read_index(r) <= 0:
                return None
            bits = r.index()
            if bits != (n + 7) // 8:
                return None
            r.take(bits)
            r.i32()
        return r.p
    except FormatError:
        return None


def kmeshprops_end(d, at, end, prof):
    """UKMeshProps::Serialize after the tags at d[at]: the inertia tensor (6 floats), COMOffset, AggGeom (spheres:
    a matrix and the radius; boxes: a matrix and three lengths; cylinders: a matrix, radius and height; convex
    elements: a matrix and their vertices). Its end, or None."""
    try:
        r = Reader(d, at, end)
        r.take(24 + 12)
        for size in (68, 76, 72):
            r.take(size * r.index())
        for _ in range(r.index()):
            r.take(64)
            r.take(12 * r.index())
        return r.p
    except FormatError:
        return None


def terrainsector_end(d, at, end, prof):
    """UTerrainSector::Serialize after the tags at d[at]: the TerrainInfo, QuadsX, QuadsY, OffsetX, OffsetY, the
    BoundingBox, the LightInfos (light actor, visibility bytes). Its end, or None when the numbers are not a
    sector's."""
    try:
        r = Reader(d, at, end)
        if prof.read_index(r) <= 0:
            return None
        qx, qy, ox, oy = struct.unpack('<4i', r.take(16))
        if not (0 < qx <= 256 and 0 < qy <= 256 and 0 <= ox < 4096 and 0 <= oy < 4096):
            return None
        box = struct.unpack('<6f', r.take(24))
        if r.u8() > 1 or not all(abs(v) < 1e7 for v in box):
            return None
        n = r.index()
        if not 0 <= n < 4096:
            return None
        for _ in range(n):
            prof.read_index(r)
            r.take(r.index())
        return r.p
    except FormatError:
        return None


def terraininfo_end(d, at, end, prof):
    """ATerrainInfo::Serialize after the tags at d[at]: Sectors, Vertices (12 bytes each), SectorsX, SectorsY,
    FaceNormals (24 bytes), ToWorld and ToHeightmap (FCoords, 48 bytes each), HeightmapX, HeightmapY, VertexColors
    (4 bytes). Its end, or None."""
    try:
        r = Reader(d, at, end)
        for _ in range(r.index()):
            prof.read_index(r)
        r.take(12 * r.index())
        sx, sy = struct.unpack('<2i', r.take(8))
        if not (0 <= sx <= 256 and 0 <= sy <= 256):
            return None
        r.take(24 * r.index())
        r.take(96)
        hx, hy = struct.unpack('<2i', r.take(8))
        if not (0 <= hx <= 8192 and 0 <= hy <= 8192):
            return None
        r.take(4 * r.index())
        return r.p
    except FormatError:
        return None


def polys_end(d, at, end, prof):
    """UPolys::Serialize after the tags at d[at]: the count twice, then each FPoly (vertex count, Base, Normal,
    TextureU, TextureV, the vertices, PolyFlags, Actor, Material, ItemName, iLink, iBrushPoly, LightMapScale). Its
    end, or None."""
    try:
        r = Reader(d, at, end)
        n, m = struct.unpack('<2i', r.take(8))
        if n != m or not 0 <= n < 1 << 20:
            return None
        for _ in range(n):
            nv = r.index()
            if not 3 <= nv <= 16:
                return None
            r.take(48 + 12 * nv + 4)
            prof.read_index(r)
            prof.read_index(r)
            r.index()
            r.index()
            r.index()
            r.take(4)
        return r.p
    except FormatError:
        return None


def convexvolume_end(d, at, end, prof):
    """UConvexVolume::Serialize after the tags at d[at]: UPrimitive's box and sphere, Faces (a plane and its
    vertices), Edges (four i32 each), the BoundingBox. Its end, or None."""
    if not primitive_ok(d, at, end):
        return None
    try:
        r = Reader(d, at + 41, end)
        for _ in range(r.index()):
            r.take(16)
            r.take(12 * r.index())
        r.take(16 * r.index())
        r.take(25)
        return r.p
    except FormatError:
        return None


# Native classes whose data a walker checks to its exact end: (data, start after the tags, limit, profile) -> end.
NATIVE_ENDS = {'StaticMeshInstance': staticmeshinstance_end, 'KMeshProps': kmeshprops_end,
               'TerrainSector': terrainsector_end, 'TerrainInfo': terraininfo_end, 'Polys': polys_end,
               'ConvexVolume': convexvolume_end}


def primitive_ok(d, at, end):
    """UPrimitive's BoundingBox (two vectors and a valid byte) and BoundingSphere at d[at]: plausible numbers."""
    if at + 41 > min(end, len(d)):
        return False
    box = struct.unpack_from('<6f', d, at)
    valid = d[at + 24]
    sphere = struct.unpack_from('<4f', d, at + 25)
    if valid not in (0, 1) or any(not -1e7 < v < 1e7 for v in box + sphere) or sphere[3] < 0:
        return False
    return not valid or all(box[k] <= box[k + 3] for k in range(3))


class StreamPackage:
    """A package the stream holds: its header and what was cut of its exports."""

    def __init__(self, header, name):
        self.header, self.name = header, name
        self.pkg = header.pkg
        self.cuts = {}          # export index -> Cut
        self.order = []         # export indices in the order the stream holds them
        self._paths = self._sizes = self._offsets = None

    def find(self, path, cls):
        """The export of this package at path (names below the package) of class cls: (self, index) or None."""
        if self._paths is None:
            pkg = self.pkg
            self._paths = {}
            for i in range(len(pkg.exports)):
                self._paths.setdefault((pkg.export_path(i).lower(), pkg.export_class(i).lower()), i)
        i = self._paths.get(('.'.join(path).lower(), cls.lower()))
        return None if i is None else (self, i)

    def by_size(self, size, flags):
        """The loadable tags-only exports of this size, with or without a state frame, in table order."""
        if self._sizes is None:
            pkg = self.pkg
            self._sizes = {}
            for i, e in enumerate(pkg.exports):
                if e.runtime() and e.size and pkg.export_class(i) not in NATIVE:
                    self._sizes.setdefault((e.size, e.flags & ue2fmt.RF_HasStack), []).append(i)
        return self._sizes.get((size, flags & ue2fmt.RF_HasStack), ())

    def at_offset(self, v):
        """The export whose data holds file offset v (its end included), or None."""
        if self._offsets is None:
            self._offsets = sorted((e.offset, i) for i, e in enumerate(self.pkg.exports) if e.size)
        k = bisect.bisect_left(self._offsets, (v, -1)) - 1
        if k < 0:
            return None
        o, i = self._offsets[k]
        return i if o < v <= o + self.pkg.exports[i].size else None


class Replay:
    """The cut of one stream: the loader's order replayed over the recorded bytes. UGameEngine::LoadMap loads
    the level's Level; serialising an object creates the objects it refers to (CreateExport, outers first), and
    UObject::EndLoad loads them in the order they were created; a Level preloads its Model last, a Model its Polys.
    The front of that queue is looked for at each position; an export the queue does not name (a reference in
    native data the replay does not read) is recognised by its data: a tags-only export by its size, a static
    mesh or a texture by the file offset its first lazy array's SeekPos gives."""

    PENDING = 24        # how far into the queue of created objects a start is looked for

    def __init__(self, d, start, end, known, packages, headers):
        self.d, self.start, self.end, self.known = d, start, end, known
        self.packages = packages
        self.heads = {h.start: h for h in headers}
        self.matcher = Matcher(known, d)
        self._heads_at, self._heads = None, {}
        self.by_name = {}
        for sp in self.packages:
            root = sp.name.replace('\\', '/').rsplit('/', 1)[-1].rsplit('.', 1)[0].lower()
            self.by_name[root] = sp
        self.pending = []       # (StreamPackage, export index) the loader created and has not loaded yet
        self.passed = []        # queued exports found nowhere the queue said
        self.trace = []         # (position, package, export, how it was found: its place in the queue, or not)
        self.run_end = None     # where the last run of known reads ended
        self.lit = set()        # (package id, export) of the Models with light maps: the levels' own
        self.paths = {}         # ReachSpec export -> the NavigationPoint whose PathList holds it
        self.upstream = {}      # ReachSpec export -> the NavigationPoint whose UpstreamPaths names it (its End)
        self.path_order = {}    # NavigationPoint export -> its PathList
        self.settled = 0        # ReachSpecs given to another export by settle_paths()
        self.lazy_found = self.lazy_missing = 0  # texture mips read on their own, found and not (lazy_loads)
        self.alone = 0          # exports whose data is the None tag alone (tags_alone)
        self.specs_found = 0    # ReachSpecs found next to their NavigationPoint's others (more_specs)
        self.later = 0          # queued exports found in the bytes nothing explained (found_later)
        self.recognised = []    # (package name, export index) found by their data, not by the queue
        self.unexplained = []
        self.ambiguous = []
        self.missing = []

    # -- one export
    def cut(self, sp, i, p, pieced=True, nested=False):
        """Export i of sp at p: a Cut, or None when its data does not start here. Nested preloads (a Model's
        Polys) are cut too; pieced: a tags-only export's tags may be interrupted by other reads (_interrupted);
        nested: read inside another export's data (a native export cut by its size alone is otherwise checked to be
        followed by something the replay knows, continues())."""
        pkg = sp.pkg
        e = pkg.exports[i]
        if p + 1 > self.end:
            return None
        head = self.head_at(sp, e.flags, p)
        cls = pkg.export_class(i)
        if cls not in NATIVE:
            if head == e.size and p + e.size <= self.end:
                if not self.names_fit(sp, i, self.d, p, p + e.size):
                    return None
                return Cut(self.d[p:p + e.size], [], e.size, 0)
            if pieced and (head is None or head > e.size) and self._starts_like(sp, i, p):
                return self._interrupted(sp, i, p)
            return None
        if head is None or head > e.size or head > 1 and not self.names_fit(sp, i, self.d, p, p + head):
            return None
        if cls in ('StaticMesh', 'Model') and not primitive_ok(self.d, p + head, p + e.size):
            return None
        if cls in TEXTURES:
            return lazy_texture(self.d, p, head, e)
        if cls == 'StaticMesh':
            return lazy_staticmesh(self.d, p, e, pkg, head, self.end)
        if cls == 'Model':
            return self._model(sp, i, p, head)
        if cls == 'Level':
            return self._level(sp, i, p, head)
        walk = NATIVE_ENDS.get(cls)
        if walk is not None:
            return Cut(self.d[p:p + e.size], [], e.size, 0) if walk(
                self.d, p + head, min(self.end, p + e.size), pkg.profile) == p + e.size else None
        if p + e.size > self.end or not nested and not self.continues(p + e.size):
            return None
        return Cut(self.d[p:p + e.size], [], e.size, 0)

    def continues(self, q):
        """Whether something the replay knows starts at q (after an export cut by its size alone): a package header,
        a read of a known package, another export's tags, or the end of the stream."""
        if q >= self.end or q in self.heads or self.matcher.long_run(q, 12):
            return True
        return any(self.head_at(sp, flags, q) is not None for sp in self.packages if sp.header.start <= q
                   for flags in (0, ue2fmt.RF_HasStack))

    def _model(self, sp, i, p, head):
        """A Model: its data up to its Polys reference (model_polys_ref), then the Polys when the reference
        preloaded it there, then the rest of its data."""
        pkg = sp.pkg
        e = pkg.exports[i]
        d = self.d
        try:
            q, ref = model_polys_ref(d, p + head, min(self.end, p + e.size), pkg.profile)
        except FormatError:
            return None
        # only a level's own Model has light maps, the walk stops before them (False)
        lit = False if (id(sp), i) in self.lit else -1
        j = ref - 1
        # a Model's Polys is its own: one another Model loaded says this is not where the Model starts
        if ref > len(pkg.exports) or ref > 0 and (pkg.export_class(j) != 'Polys' or j in sp.cuts):
            return None
        if 0 < ref and j not in sp.cuts and pkg.exports[j].runtime() and pkg.exports[j].size:
            pe = pkg.exports[j]
            polys = self.cut(sp, j, q, nested=True)
            rest = e.size - (q - p)
            if polys is None or polys.taken != pe.size or q + pe.size + rest > self.end:
                return None
            # a level's brush Model names polys of its own Polys only (its surfaces' brush polys)
            if sp is self.packages[0] and lit == -1:
                try:
                    count = struct.unpack_from('<i', polys.data, ue2fmt.tags_end(pkg, polys.data, pe.flags))[0]
                    if model_brush_poly(d, p + head, q, pkg.profile) >= count:
                        return None
                except (FormatError, struct.error):
                    return None
            data = d[p:q] + d[q + pe.size:q + pe.size + rest]
            if model_tail_end(data, q - p, len(data), pkg.profile) not in (len(data), lit):
                return None
            c = Cut(data, [], e.size + pe.size, 0)
            c.nested = [(sp, j, polys)]
            return c
        if p + e.size > self.end or model_tail_end(d, q, p + e.size, pkg.profile) not in (p + e.size, lit):
            return None
        return Cut(d[p:p + e.size], [], e.size, 0)

    def names_fit(self, sp, i, data, at, end):
        """Whether every tag at data[at:end] names a property of export i's class (or a super class), when the
        script packages define the class."""
        pkg = sp.pkg
        cls = pkg.export_class(i).lower()
        types = self.known.types
        try:
            for t in ue2fmt.tags(pkg, data, pkg.exports[i].flags, at, end):
                if types.has(cls, t.name(pkg).lower()) is False:
                    return False
        except FormatError:
            return False
        return True

    def head_at(self, sp, flags, p):
        """The length of a state frame (flags) and tags of sp's at p, checked against its tables, or None;
        remembered for the position."""
        if self._heads_at != p:
            self._heads_at, self._heads = p, {}
        key = (id(sp), flags & ue2fmt.RF_HasStack)
        if key not in self._heads:
            head = uc2xpkg.check_object_head(self.d, flags, sp.pkg, p, self.end - p)
            if head is not None and flags & ue2fmt.RF_HasStack and not self.frame_ok(sp.pkg, p):
                head = None
            self._heads[key] = head
        return self._heads[key]

    def frame_ok(self, pkg, p):
        """Whether the state frame at p names a class or a state as the code it runs (Node) and as its state
        (StateNode), and a class Node runs no code (its code offset is INDEX_NONE)."""
        try:
            r = Reader(self.d, p, self.end)
            kinds = []
            for _ in range(2):
                ref = pkg.profile.read_index(r)
                if ref == 0 or not -len(pkg.imports) <= ref <= len(pkg.exports) or \
                        pkg.ref_class(ref) not in ('Class', 'State'):
                    return False
                kinds.append(pkg.ref_class(ref))
            if pkg.profile.family == 'ue2-ut' and kinds[0] == 'Class':
                r.take(12)
                if r.index() != -1:
                    return False
        except FormatError:
            return False
        return True

    def _starts_like(self, sp, i, p):
        """Whether export i's state frame and first two tags parse at p (remembered for the position)."""
        pkg = sp.pkg
        flags = pkg.exports[i].flags
        key = ('starts', id(sp), flags & ue2fmt.RF_HasStack)
        self.head_at(sp, flags, p)
        if key not in self._heads:
            try:
                it = ue2fmt.tags(pkg, self.d, flags, p, self.end, strict=True)
                for _ in range(2):
                    next(it)
                self._heads[key] = True
            except (FormatError, StopIteration):
                self._heads[key] = False
        return self._heads[key]

    def skip_known(self, x):
        """Stream position after the reads of known packages (and package headers) at x."""
        while x < self.end:
            h = self.heads.get(x)
            q = h.end if h is not None else self.matcher.consume(x, self.end)
            if q == x:
                return x
            x = q
        return x

    def _interrupted(self, sp, i, p):
        """A tags-only export whose tags a nested load interrupted: after a tag that does not parse, the reads of
        known packages there are passed over and the tags go on. The tags must account for SerialSize exactly. A
        Cut or None."""
        pkg = sp.pkg
        e = pkg.exports[i]
        d = self.d
        prof = pkg.profile
        none = pkg.none_index()
        if e.flags & ue2fmt.RF_HasStack and not self.frame_ok(pkg, p):
            return None
        saved = self.matcher.state()
        try:
            r = Reader(d, p, self.end)
            prof.skip_frame(r, e.flags, pkg, strict=True)
            data = bytearray(d[p:r.p])
            x = r.p
            skipped = False
            while True:
                try:
                    rr = Reader(d, x, self.end)
                    t = prof.tag(rr, pkg, none, strict=True)
                    if not t.last:
                        if t.type == 0:
                            raise FormatError('tag type 0')
                        rr.take(0 if t.type == ue2fmt.BOOL else t.size)
                    if len(data) + rr.p - x > e.size:
                        raise FormatError('past SerialSize')
                except FormatError:
                    q = self.skip_known(x) if len(data) > 0 else x
                    if q == x or skipped and q - x < 2:
                        raise
                    x = q
                    skipped = True
                    continue
                skipped = False
                data += d[x:rr.p]
                x = rr.p
                if t.last:
                    break
        except FormatError:
            self.matcher.restore(saved)
            return None
        if len(data) != e.size or not self.names_fit(sp, i, bytes(data), 0, len(data)):
            self.matcher.restore(saved)
            return None
        return Cut(bytes(data), [], x - p, 0)

    def _level(self, sp, i, p, head):
        """A Level: its tags, its actor count twice, the actors, then its URL and the rest (level_tail). Creating
        each actor loads its class first, so reads of the script packages come between the actors: the list's span
        up to the URL is run through the known-read matcher, and what is left must be the actors, n distinct ones,
        once the smallest leftover pieces that account for SerialSize are dropped."""
        pkg = sp.pkg
        e = pkg.exports[i]
        d = self.d
        try:
            r = Reader(d, p + head, self.end)
            n = r.i32()
            if r.i32() != n or not 0 < n < 65536:
                return None
            first = pkg.profile.read_index(Reader(d, r.p, self.end))
        except FormatError:
            return None
        # the first actor is the level's LevelInfo
        if not 0 < first <= len(pkg.exports) or not self.is_a(pkg.export_class(first - 1), 'levelinfo'):
            return None
        refs_at = r.p
        for x in range(refs_at + n, min(self.end - 16, refs_at + 5 * n + (1 << 16))):
            ln = d[x]
            if not 0 < ln <= 64 or d[x + ln] != 0 or not d[x + 1:x + ln].isascii():
                continue
            end = level_tail(d, x, self.end, pkg)
            if end is None:
                continue
            want = e.size - (refs_at - p) - (end - x)
            if want < n:
                continue
            saved = self.matcher.state()
            pieces = []
            eaten = []          # known runs, which can be actor references by chance
            y = refs_at
            loose = refs_at
            while y < x:
                q = self.matcher.consume(y, x)
                if q > y:
                    if y > loose:
                        pieces.append((loose, y))
                    eaten.append((y, min(q, x)))
                    y = loose = min(q, x)
                else:
                    y += 1
            if x > loose:
                pieces.append((loose, x))
            refs = self._actor_list(pkg, d, pieces, n, want, eaten)
            if refs is None:
                self.matcher.restore(saved)
                continue
            return Cut(d[p:refs_at] + refs + d[x:end], [], end - p, 0)
        return None

    def is_a(self, cls, base):
        """Whether class cls is base or a subclass of it (the script packages' class tree)."""
        cls = cls.lower()
        for _ in range(64):
            if cls == base:
                return True
            cls = self.known.types.supers.get(cls)
            if cls is None:
                return False
        return False

    def _actor_list(self, pkg, d, pieces, n, want, eaten=()):
        """The actor list's bytes (want of them, n references) from the pieces of its span the matcher left.
        The list names actors once each (those the Xbox does not load too) or None; a class load follows the
        actor whose creation needed it, so a piece of the list is whole compact references, and one a load
        follows ends with an actor. Pieces that keep to that are the list's; of the others (reads the matcher
        did not explain, around references) the longest run of references to actors no other piece names is;
        when bytes are still wanted, a known run that is references to actors no piece names is the list's (a
        chance match). None when no choice gives n distinct references in want bytes."""
        prof = pkg.profile

        def tokens(a, z):
            r = Reader(d, a, z)
            out = []
            try:
                while r.p < z:
                    at = r.p
                    x = prof.read_index(r)
                    out.append((at, r.p, x))
            except FormatError:
                return out, False
            return out, True

        def actor(x):
            if x == 0:
                return True
            if not 0 < x <= len(pkg.exports):
                return False
            cls = pkg.export_class(x - 1).lower()
            return cls not in self.known.types.supers or self.is_a(cls, 'actor')

        actors = {k + 1 for k in range(len(pkg.exports)) if self.is_a(pkg.export_class(k).lower(), 'actor')}

        def fits(segs):
            refs = []
            for a, z in segs:
                got, whole = tokens(a, z)
                if not whole:
                    return None
                refs += [x for _, _, x in got]
            real = [x for x in refs if x]
            if len(refs) != n or sum(z - a for a, z in segs) != want or len(set(real)) != len(real) or \
                    not all(actor(x) for x in real):
                return None
            return b''.join(d[a:z] for a, z in sorted(segs))
        if sum(z - a for a, z in pieces) == want:
            got = fits(pieces)
            if got is not None:
                return got
        if sum(z - a for a, z in pieces) > 4 * want + 4096:
            return None
        # whole pieces of references, the first one (it starts with the LevelInfo) and the larger ones first
        parsed = []
        for k, (a, z) in enumerate(pieces):
            got, whole = tokens(a, z)
            refs = [x for _, _, x in got]
            ok = whole and refs and all(actor(x) for x in refs) and (k == len(pieces) - 1 or refs[-1] != 0)
            parsed.append((ok, got))
        named = set()
        kept = []
        dirty = []
        for k in sorted(range(len(pieces)), key=lambda k: (k != 0, -(pieces[k][1] - pieces[k][0]))):
            ok, got = parsed[k]
            real = [x for _, _, x in got if x]
            if ok and not named & set(real) and len(set(real)) == len(real):
                kept.append(pieces[k])
                named |= set(real)
            elif not ok:
                dirty.append(pieces[k])
        # the longest run of references to unnamed actors in each other piece, one that ends it first
        for a, z in sorted(dirty, key=lambda pc: pc[0]):
            best = None
            s = a
            bounds = set()
            while s < z:
                if s in bounds:
                    s += 1
                    continue
                r = Reader(d, s, z)
                seen = set()
                score = 0
                end = s
                try:
                    while r.p < z:
                        at = r.p
                        x = prof.read_index(r)
                        if x and (x not in actors or x in named or x in seen):
                            break
                        if x:
                            seen.add(x)
                            score += 1
                        bounds.add(at)
                        end = r.p
                except FormatError:
                    pass
                # a run that ends the piece (a class load follows its last actor) comes first
                rank = (end == z, score)
                if score >= 2 and (best is None or rank > best[0]):
                    best = (rank, s, end, seen)
                s += 1
            if best is not None:
                kept.append((best[1], best[2]))
                named |= best[3]
        for a, z in eaten if sum(z - a for a, z in kept) < want else ():
            got, whole = tokens(a, z)
            real = [x for _, _, x in got if x]
            if whole and real and all(x in actors and x not in named for x in real) and \
                    len(set(real)) == len(real):
                kept.append((a, z))
                named |= set(real)
        kept.sort()
        whole = [sg in pieces for sg in kept]      # a piece kept whole, not a run found inside one
        got = fits(kept)
        if got is not None:
            return got
        # actors no run names, right after or before one: the known read next to them took their bytes by chance
        if sum(z - a for a, z in kept) < want:
            limit = pieces[-1][1]
            for k in range(len(kept)):
                a, z = kept[k]
                nxt = kept[k + 1][0] if k + 1 < len(kept) else limit
                r = Reader(d, z, nxt)
                try:
                    while r.p < nxt:
                        x = prof.read_index(r)
                        if not x or x not in actors or x in named:
                            break
                        named.add(x)
                        z = r.p
                except FormatError:
                    pass
                prev = kept[k - 1][1] if k else a
                while k and a - 2 >= prev:
                    x = prof.read_index(Reader(d, a - 2, a))
                    if not x or x not in actors or x in named or d[a - 2] & 0x40 == 0:
                        break
                    named.add(x)
                    a -= 2
                kept[k] = (a, z)
            got = fits(kept)
            if got is not None:
                return got
        # the references at the ends of runs are the uncertain ones: take some away or add None ones
        count = sum(len(tokens(a, z)[0]) for a, z in kept)
        over = count - n
        over_bytes = sum(z - a for a, z in kept) - want
        if 0 < over <= 4 and over_bytes >= over:
            ends = []           # (segment, side, references peeled, their bytes)
            for k, (a, z) in enumerate(kept):
                got = tokens(a, z)[0]
                for m in range(1, min(3, len(got) - 1) + 1):
                    # a whole piece gives up only None references; a run found inside one any
                    if k and (not whole[k] or all(x == 0 for _, _, x in got[:m])):
                        ends.append((k, 'head', m, got[m - 1][1] - got[0][0]))
                    if k < len(kept) - 1 and (not whole[k] or all(x == 0 for _, _, x in got[-m:])):
                        ends.append((k, 'tail', m, got[-1][1] - got[-m][0]))
            for size in range(1, over + 1):
                for drop in itertools.combinations(ends, size) if len(ends) <= 96 else ():
                    if sum(m for _, _, m, _ in drop) != over or sum(sz for _, _, _, sz in drop) != over_bytes or \
                            len({(k, side) for k, side, _, _ in drop}) != size:
                        continue
                    segs = list(kept)
                    for k, side, m, sz in drop:
                        a, z = segs[k]
                        segs[k] = (a + sz, z) if side == 'head' else (a, z - sz)
                    got = fits([sg for sg in segs if sg[1] > sg[0]])
                    if got is not None:
                        return got
        elif over < 0 and over == over_bytes:
            taken = set()
            for a, z in kept:
                taken.update(range(a, z))
            ends = []
            for k, (a, z) in enumerate(kept):
                if k and d[a - 1] == 0 and a - 1 not in taken:
                    ends.append((k, 'head'))
                if d[z] == 0 and z not in taken and z < pieces[-1][1]:
                    ends.append((k, 'tail'))
            for add in itertools.combinations(ends, -over) if -over <= 6 else ():
                segs = list(kept)
                for k, side in add:
                    a, z = segs[k]
                    segs[k] = (a - 1, z) if side == 'head' else (a, z + 1)
                got = fits(segs)
                if got is not None:
                    return got
        return None

    def take(self, sp, i, c):
        for nsp, j, nc in c.nested:
            self.take(nsp, j, nc)
        if sp.pkg.export_class(i) not in TEXTURES + ('StaticMesh',):
            # SeekPos fields of lazy arrays read whole are file offsets of the package the stream came from
            c.data, found = lazy_bytes(c.data, sp.pkg.exports[i].offset, c.lazy)
            c.lazy = sorted(set(c.lazy) | set(found))
        sp.cuts[i] = c
        sp.order.append(i)
        if (sp, i) in self.pending:
            self.pending.remove((sp, i))
        pkg = sp.pkg
        e = pkg.exports[i]
        refs = []
        try:
            r = Reader(c.data)
            if e.flags & ue2fmt.RF_HasStack:
                refs += [pkg.profile.read_index(r), pkg.profile.read_index(r)]
                r = Reader(c.data)
                pkg.profile.skip_frame(r, e.flags)
            end = tag_refs(pkg, self.known.types, pkg.export_class(i).lower(), c.data, r.p, len(c.data), refs)
            cls = pkg.export_class(i)
            if sp is self.packages[0]:
                for t in ue2fmt.tags(pkg, c.data, e.flags):
                    if t.type == ue2fmt.ARRAY and t.name(pkg) == 'PathList':
                        v = Reader(c.data, t.value_at, t.end)
                        order = [pkg.profile.read_index(v) - 1 for _ in range(v.index())]
                        self.path_order[i] = order
                        for j in order:
                            self.paths.setdefault(j, i)
                    elif t.type == ue2fmt.OBJECT and t.name(pkg) == 'UpstreamPaths':
                        self.upstream[pkg.profile.read_index(Reader(c.data, t.value_at, t.end)) - 1] = i
            if cls == 'Level':
                got, model = level_refs(pkg, c.data, e.flags)
                refs += got
                self.lit.add((id(sp), model - 1))
            elif cls == 'TerrainInfo':
                # ATerrainInfo::Serialize: Sectors first
                r = Reader(c.data, end)
                refs += [pkg.profile.read_index(r) for _ in range(r.index())]
        except FormatError:
            pass
        for ref in list(refs) + list(c.refs):
            self.create(sp, ref, i)

    def create(self, sp, ref, by=None):
        """The loader created the object ref of sp refers to: queue it (after its outers) when the stream holds it
        and it is not loaded yet."""
        target = self.resolve(sp, ref)
        if target is None:
            return
        tsp, i = target
        e = tsp.pkg.exports[i]
        if not e.runtime() or i in tsp.cuts or (tsp, i) in self.pending:
            return
        if e.pkg > 0:
            self.create(tsp, e.pkg)
        if e.size:
            self.pending.append((tsp, i))

    def resolve(self, sp, ref):
        """(package, export index) of a reference: an export of sp, or an import of an export of another package
        the stream holds; None for the rest."""
        pkg = sp.pkg
        if ref > 0:
            return (sp, ref - 1) if ref <= len(pkg.exports) else None
        if ref == 0 or -ref > len(pkg.imports):
            return None
        path = pkg.ref_path(ref).split('.')
        tsp = self.by_name.get(path[0].lower())
        if tsp is None or tsp is sp:
            return None
        return tsp.find(path[1:], pkg.name(pkg.imports[-ref - 1][1]))

    # -- the stream
    def run(self):
        level = self.packages[0] if self.packages else None
        if level is not None:
            for i, e in enumerate(level.pkg.exports):
                if level.pkg.export_class(i) == 'Level' and e.runtime() and e.size:
                    self.pending.append((level, i))
        p = self.start
        loose = None            # start of the bytes nothing explained so far
        left = sum(1 for sp in self.packages for e in sp.pkg.exports if e.runtime() and e.size)
        while p < self.end and left > sum(len(sp.cuts) for sp in self.packages):
            h = self.heads.get(p)
            if h is not None:
                loose = self._settle(loose, p)
                p = h.end
                continue
            found = None
            if self.matcher.long_run(p):
                # a texture or static mesh whose first bytes are those of a known one is still the queue's
                found = self._checked_start(p)
                if found is None:
                    q = self.matcher.consume(p, self.end)
                    if q > p:
                        loose = self._settle(loose, p)
                        p = self.run_end = q
                        continue
            for k, (sp, i) in enumerate(self.pending[:self.PENDING] if found is None else ()):
                if sp.header.start > p:
                    continue        # no export data before its package's linker read the tables
                c = self.cut(sp, i, p)
                # past the front of the queue only a start that cannot be a chance (a few bytes) is taken
                if c is not None and (k == 0 or self.strong(sp, i, c)):
                    found = (sp, i, c)
                    break
            if found is None:
                # an export the queue passed over, read late
                for sp, i in self.passed[-self.PENDING:]:
                    if i not in sp.cuts:
                        c = self.cut(sp, i, p, pieced=False)
                        if c is not None and self.strong(sp, i, c):
                            found = (sp, i, c)
                            break
            if found is None and p == self.run_end:
                found = self._front_before(p)
            if found is None:
                q = self.matcher.consume(p, self.end)
                if q > p:
                    loose = self._settle(loose, p)
                    p = self.run_end = q
                    continue
                # an export the queue does not name starts where something else ended, not inside other reads
                if loose is None or p - loose < self.NEAR:
                    found = self.recognise(p)
            if found is None:
                if loose is None:
                    loose = p
                p += 1
                continue
            sp, i, c, p = self.reidentify(*found[:3]) + (found[3] if len(found) > 3 else p,)
            loose = self._settle(loose, p)
            self.trace.append((p, sp.name, i, self.pending.index((sp, i)) if (sp, i) in self.pending else
                               'passed' if (sp, i) in self.passed else 'recognised'))
            k = self.pending.index((sp, i)) if (sp, i) in self.pending else None
            if k is not None and k < self.PENDING:
                # what the queue held before it was not where the loader would have read it
                self.passed.extend(self.pending[:k])
                del self.pending[:k]
            self.take(sp, i, c)
            p += c.taken
            if sp.pkg.export_class(i) == 'Level':
                p = self._level_model(sp, i, p)
        self._settle(loose, self.end)
        self.settle_paths()
        self.found_later()
        self.lazy_loads()
        self.tags_alone()
        for sp, i in self.passed + self.pending:
            if i not in sp.cuts:
                self.missing.append((sp.name, i))
        return self

    def _checked_start(self, p):
        """A queued texture or static mesh (their lazy arrays' SeekPos check where they start) starting at p, or
        None: (package, export, Cut)."""
        for sp, i in self.pending[:self.PENDING] + self.passed[-self.PENDING:]:
            if i in sp.cuts or sp.header.start > p or sp.pkg.export_class(i) not in TEXTURES + ('StaticMesh',):
                continue
            c = self.cut(sp, i, p, pieced=False)
            if c is not None:
                return sp, i, c
        return None

    def _front_before(self, q):
        """At the end q of a known run, where nothing the queue holds started: a queued export whose layout is
        checked (a texture, a static mesh, a Model with the Polys it preloads, a native walked to its end)
        starting up to 3 bytes before q (the run's last bytes matched it by chance). (package, export, Cut,
        start) or None."""
        for sp, i in self.pending[:self.PENDING] + self.passed[-self.PENDING:]:
            e = sp.pkg.exports[i]
            cls = sp.pkg.export_class(i)
            if i in sp.cuts or sp.header.start > q or \
                    cls not in TEXTURES + ('StaticMesh', 'Model') and cls not in NATIVE_ENDS:
                continue
            for back in (1, 2, 3):
                at = q - back
                if at < sp.header.end:
                    break
                if cls == 'Model':
                    head = self.head_at(sp, e.flags, at)
                    try:
                        _, ref = model_polys_ref(self.d, at + head, min(self.end, at + e.size), sp.pkg.profile)
                    except (FormatError, TypeError):
                        continue
                    if not 0 < ref <= len(sp.pkg.exports) or ref - 1 in sp.cuts or \
                            sp.pkg.export_class(ref - 1) != 'Polys':
                        continue
                c = self.cut(sp, i, at, pieced=False)
                if c is not None:
                    return sp, i, c, at
        return None

    def _settle(self, start, end):
        if start is not None and end > start:
            self.unexplained.append((start, end))
        return None

    def _level_model(self, sp, i, p):
        """After a Level's data: its Model, preloaded last."""
        pkg = sp.pkg
        try:
            model = level_model_ref(sp.cuts[i].data, pkg.exports[i].flags, pkg)
        except FormatError:
            return p
        if model > 0 and model - 1 not in sp.cuts and pkg.exports[model - 1].runtime():
            c = self.cut(sp, model - 1, p)
            if c is not None:
                self.take(sp, model - 1, c)
                return p + c.taken
        return p

    def reidentify(self, sp, i, c):
        """A ReachSpec cut is the one its own data names: the first ReachSpec of that size, not cut yet, in the
        PathList of its Start (the NavigationPoint whose PathList holds it, AddReachSpec), when that is known.
        Every ReachSpec of a level looks alike but for Start and End: the queue alone cannot tell two of one size
        apart."""
        pkg = sp.pkg
        if sp is not self.packages[0] or pkg.export_class(i) != 'ReachSpec':
            return sp, i, c
        start = None
        try:
            for t in ue2fmt.tags(pkg, c.data, pkg.exports[i].flags):
                if t.name(pkg) == 'Start' and t.type == ue2fmt.OBJECT:
                    start = pkg.profile.read_index(Reader(c.data, t.value_at, t.end)) - 1
        except FormatError:
            return sp, i, c
        if self.paths.get(i) == start:
            return sp, i, c
        for j in self.path_order.get(start, ()):
            if j not in sp.cuts and pkg.exports[j].size == len(c.data) and pkg.export_class(j) == 'ReachSpec':
                return sp, j, c
        return sp, i, c

    LAZY_ALONE = 64     # bytes from which a mip read on its own is looked for by its length alone
    LAZY_ANYWHERE = 4096    # bytes from which it is looked for anywhere in a span nothing explained

    def lazy_loads(self):
        """The mips a texture's data skipped, read later on their own (TLazyArray::Load when the texture is
        precached or drawn: the compact count, then the bytes), looked for in the bytes nothing explained by
        their length, which the SeekPos gave. A texture's first such mip is read on its own: near the start of
        such bytes (anywhere in them for a large mip; its last bytes may have matched the next read by chance);
        the textures whose first mips have one length take the places found for it in the order they were
        loaded, when there are as many places as textures. Its next mips follow it one after the other. A mip
        found is put back into its texture."""
        spans = sorted(self.unexplained)
        used = []
        self.lazy_found = self.lazy_missing = 0
        by_name = {sp.name: sp for sp in self.packages}
        textures = []
        for _, name, i, _ in sorted(self.trace, key=lambda t: t[0]):
            sp = by_name[name]
            if i in sp.cuts and sp.cuts[i].gaps and (sp, i, sp.cuts[i]) not in textures:
                textures.append((sp, i, sp.cuts[i]))

        def free(at, n):
            return not any(u < at + n and at < v for u, v in used)

        def places(gap):
            out = []
            for clen in range(1, 6):
                count = gap - clen
                if count < 0 or len(pack_index(count)) != clen:
                    continue
                key = pack_index(count)
                for a, z in spans:
                    if z + 3 - a < gap:
                        continue
                    last = z + 3 - gap if gap >= self.LAZY_ANYWHERE else min(z + 3 - gap, a + self.NEAR)
                    at = self.d.find(key, a, last + 1)
                    while at >= 0:
                        if free(at, gap):
                            out.append((at, clen, count))
                            if gap < self.LAZY_ANYWHERE:
                                break
                        at = self.d.find(key, at + 1, last + 1)
            return sorted(out)

        first = {}
        for t in textures:
            gap = t[2].gaps[0][1]
            if gap >= self.LAZY_ALONE:
                first.setdefault(gap, []).append(t)
        start = {}
        for gap, ts in sorted(first.items(), key=lambda kv: -kv[0]):
            got = places(gap)
            if len(got) != len(ts):
                continue
            for t, place in zip(ts, got):
                start[(id(t[0]), t[1])] = place
                used.append((place[0], place[0] + gap))
        for sp, i, c in textures:
            pkg = sp.pkg
            head = ue2fmt.tags_end(pkg, c.data, pkg.exports[i].flags)
            mips = texture_mips(c.data, head)
            changed = False
            after = None
            for n, (k, gap) in enumerate(c.gaps):
                got = start.get((id(sp), i)) if n == 0 else None
                if got is None and after is not None:
                    for clen in range(1, 6):
                        count = gap - clen
                        if count >= 0 and self.d[after:after + clen] == pack_index(count) and free(after, gap):
                            got = (after, clen, count)
                            used.append((after, after + gap))
                            break
                if got is None:
                    self.lazy_missing += 1
                    after = None
                    continue
                at, clen, count = got
                after = at + gap
                mips[k] = (self.d[at + clen:at + clen + count], mips[k][1])
                c.skipped -= gap
                self.lazy_found += 1
                changed = True
            if changed:
                c.data, c.lazy = texture_data(c.data, head, mips)
                c.gaps = [(k, gap) for k, gap in c.gaps if not mips[k][0]]

    def found_later(self):
        """Exports the Xbox loaded that were not where the queue expected them (unplaced), looked for in the bytes
        nothing explained: one whose layout the cook checks (a Model with the Polys it preloads, a class with a walker,
        tags-only data of STRONG bytes or more whose names fit its class), starting in such bytes and overlapping no
        cut (reads of known packages matched there by chance do not count). Every place found must give the same
        bytes. Shorter tags-only exports are placed by class and size (_same_small). A placed export queues what it
        refers to, which is looked for in turn."""
        self.later = 0
        for _ in range(4):
            used = self.used_spans()
            starts = [a for a, _ in used]
            ends = list(itertools.accumulate((b for _, b in used), max))

            def free(q, n):
                k = bisect.bisect_left(starts, q + n)
                return k == 0 or ends[k - 1] <= q

            want = self.unplaced()
            placed = 0
            for sp, i in want:
                pkg = sp.pkg
                e = pkg.exports[i]
                cls = pkg.export_class(i)
                if i in sp.cuts or not (cls == 'Model' or cls in NATIVE_ENDS or
                                        cls not in NATIVE and e.size >= self.STRONG):
                    continue
                found = []
                for a, b in self.unexplained:
                    for q in range(a, b):
                        c = self.cut(sp, i, q, pieced=False)
                        if c is not None and free(q, c.taken):
                            found.append((q, c))
                if not found or len({c.data for _, c in found}) != 1:
                    continue
                q, c = found[0]
                self.trace.append((q, sp.name, i, 'found later'))
                if (sp, i) in self.passed:
                    self.passed.remove((sp, i))
                self.take(sp, i, c)
                self.unexplained = [x for a, b in self.unexplained for x in
                                    ((a, min(b, q)), (max(a, q + c.taken), b)) if x[0] < x[1]]
                placed += 1
            placed += self._same_small(free)
            self.later += placed
            if not placed:
                break

    def unplaced(self):
        """The exports the Xbox loaded that no cut placed yet: the ones the loader queued, and every export of the
        level's package with a load flag (loading a level loads them all), queued or not."""
        out = [(sp, i) for sp, i in self.passed + self.pending if i not in sp.cuts]
        if self.packages:
            sp = self.packages[0]
            seen = {i for x, i in out if x is sp}
            out += [(sp, i) for i, e in enumerate(sp.pkg.exports)
                    if e.runtime() and e.size and i not in sp.cuts and i not in seen]
        return out

    def _same_small(self, free):
        """Queued tags-only exports shorter than STRONG, not found, by class and size: when the bytes nothing
        explained hold exactly as many places with tags of that size whose names fit the class, and every place
        holds the same bytes, those are their data (which place is whose does not matter). free(q, n): whether
        no cut overlaps there. The number placed."""
        groups = {}
        for sp, i in self.unplaced():
            e = sp.pkg.exports[i]
            cls = sp.pkg.export_class(i)
            if i not in sp.cuts and cls not in NATIVE and 1 < e.size < self.STRONG:
                groups.setdefault((id(sp), cls, e.size, e.flags & ue2fmt.RF_HasStack), []).append((sp, i))
        placed = 0
        for members in groups.values():
            sp, i0 = members[0]
            n = sp.pkg.exports[i0].size
            found = []
            for a, b in self.unexplained:
                q = a
                while q + n <= b:
                    c = self.cut(sp, i0, q, pieced=False)
                    if c is not None and free(q, n):
                        found.append((q, c))
                        q += n
                    else:
                        q += 1
            if len(found) != len(members) or len({c.data for _, c in found}) != 1:
                continue
            for (sp, i), (q, c) in zip(members, found):
                self.trace.append((q, sp.name, i, 'found later'))
                if (sp, i) in self.passed:
                    self.passed.remove((sp, i))
                self.take(sp, i, Cut(c.data, [], n, 0))
            spans = [(q, q + n) for q, _ in found]
            self.unexplained = [x for a, b in self.unexplained for x in self._minus(a, b, spans)]
            placed += len(members)
        return placed

    @staticmethod
    def _minus(a, b, spans):
        """The parts of [a, b) no span covers."""
        out = [(a, b)]
        for u, v in spans:
            out = [x for c, d in out for x in ((c, min(d, u)), (max(c, v), d)) if x[0] < x[1]]
        return out

    def tags_alone(self):
        """Exports not found whose data can only be the None tag that ends an object's tags: no state frame, no
        native data, a SerialSize of that tag's length (the groups of a package). Their data is that tag."""
        self.alone = 0
        for sp in self.packages:
            pkg = sp.pkg
            if pkg.profile.family != 'ue2-ut' or pkg.none_index() < 0:
                continue
            none = pack_index(pkg.none_index())
            for i, e in enumerate(pkg.exports):
                if i in sp.cuts or not e.runtime() or e.size != len(none) or e.flags & ue2fmt.RF_HasStack or \
                        pkg.export_class(i) in NATIVE:
                    continue
                sp.cuts[i] = Cut(none, [], 0, 0)
                self.alone += 1

    def settle_paths(self):
        """Every ReachSpec cut, given to the PathList its Start names: each NavigationPoint's ReachSpecs, in the
        order the stream holds them, fill its PathList's entries of their size in order (reidentify() does it as
        they are cut; this settles the ones cut before their NavigationPoint's PathList was read). A PathList with
        more entries than ReachSpecs cut for it takes the ones next to them in the stream (more_specs)."""
        if not self.packages:
            return
        sp = self.packages[0]
        pkg = sp.pkg
        specs = [(p, i) for p, name, i, _ in self.trace if name == sp.name and i in sp.cuts and
                 pkg.export_class(i) == 'ReachSpec']
        by_start = {}
        for p, i in sorted(specs):
            start = self.spec_start(pkg, i, sp.cuts[i].data)
            if start is not None:
                by_start.setdefault(start, []).append((p, i, sp.cuts[i]))
        used = self.used_spans()
        moved = {}
        left = []
        for start, cut in by_start.items():
            entries = [j for j in self.path_order.get(start, ()) if pkg.export_class(j) == 'ReachSpec']
            if len(entries) > len(cut):
                cut = self.more_specs(sp, start, cut, entries, used)
            if sorted(entries) == sorted(-1 if i is None else i for _, i, _ in cut):
                continue
            free = list(entries)
            for _, i, c in cut:
                size = len(c.data)
                j = next((j for j in free if pkg.exports[j].size == size), None)
                if j is None:
                    left.append(c)
                    continue
                free.remove(j)
                if j != i:
                    moved[j] = c
        # a ReachSpec in no PathList, named by the UpstreamPaths of its End: the data no PathList took that
        # ends there, when exactly one of its size does
        for j, end in self.upstream.items():
            if not 0 <= j < len(pkg.exports) or pkg.export_class(j) != 'ReachSpec' or j in self.paths or \
                    j in moved or j in sp.cuts and id(sp.cuts[j]) not in {id(c) for c in moved.values()}:
                continue
            got = [c for c in left if len(c.data) == pkg.exports[j].size and self.spec_end(pkg, c.data) == end]
            if len(got) == 1:
                moved[j] = got[0]
                left.remove(got[0])
        if moved:
            given = {id(c) for c in moved.values()}
            owned = {i for cut in by_start.values() for _, i, _ in cut if i is not None}
            for j, c in list(moved.items()):
                sp.cuts[j] = c
            # an export whose data went to another and got none back has no data
            for i in owned:
                if i not in moved and id(sp.cuts.get(i)) in given:
                    del sp.cuts[i]
            self.settled = len(moved)

    def spec_start(self, pkg, i, data):
        """The export index of the NavigationPoint a ReachSpec's data names as its Start, or None."""
        try:
            for t in ue2fmt.tags(pkg, data, pkg.exports[i].flags if i is not None else 0):
                if t.name(pkg) == 'Start' and t.type == ue2fmt.OBJECT:
                    return pkg.profile.read_index(Reader(data, t.value_at, t.end)) - 1
        except FormatError:
            pass
        return None

    def spec_end(self, pkg, data):
        """The export index of the NavigationPoint a ReachSpec's data names as its End, or None."""
        try:
            for t in ue2fmt.tags(pkg, data, 0):
                if t.name(pkg) == 'End' and t.type == ue2fmt.OBJECT:
                    return pkg.profile.read_index(Reader(data, t.value_at, t.end)) - 1
        except FormatError:
            pass
        return None

    def used_spans(self):
        """The stream spans the cuts took: [(start, end)] sorted. A cut of one byte (the None tag alone, which any
        zero byte gives) says nothing about where it was read and takes no span."""
        spans = []
        by_name = {x.name: x for x in self.packages}
        for p, name, i, _ in self.trace:
            x = by_name.get(name)
            c = x.cuts.get(i) if x is not None else None
            if c is not None and c.taken > 1:
                spans.append((p, p + c.taken))
        return sorted(spans)

    def more_specs(self, sp, start, cut, entries, used):
        """The ReachSpecs of a NavigationPoint's PathList the loader read with the ones cut for it (one read
        of neighbouring exports) but the queue did not name: the data right after one of them or right before
        the first that is a ReachSpec of an entry's size naming the same Start and that no cut took. cut: [(stream
        position, export or None, Cut)] in stream order; returns it with those added."""
        pkg = sp.pkg
        sizes = sorted({pkg.exports[j].size for j in entries})
        cut = list(cut)
        starts = [a for a, _ in used]

        def free(q, n):
            k = bisect.bisect_right(starts, q + n - 1)
            return all(not (a < q + n and q < b) for a, b in used[max(0, k - 64):k])

        while len(cut) < len(entries):
            taken = {p for p, _, _ in cut}
            found = None
            for q in sorted({p + len(c.data) for p, _, c in cut} | {cut[0][0] - n for n in sizes}):
                if q in taken:
                    continue
                for n in sizes:
                    if q < self.start or q + n > self.end or not free(q, n):
                        continue
                    if uc2xpkg.check_object_head(self.d, 0, pkg, q, n) != n:
                        continue
                    data = bytes(self.d[q:q + n])
                    if self.spec_start(pkg, None, data) == start:
                        found = (q, None, Cut(data, [], n, 0))
                        break
                if found:
                    break
            if found is None:
                break
            cut.append(found)
            cut.sort(key=lambda x: x[0])
            used.append((found[0], found[0] + len(found[2].data)))
            used.sort()
            starts[:] = [a for a, _ in used]
            self.specs_found += 1
        return cut

    STRONG = 16         # bytes of tags from which a start found away from the queue's front is taken
    NEAR = 64           # how far into bytes nothing explained an export is still looked for by its data

    def strong(self, sp, i, c):
        """Whether a cut is no chance match: a class whose layout was checked (a Model with the Polys it
        preloads), or a tags-only export long enough; native data cut by its size alone is not."""
        cls = sp.pkg.export_class(i)
        if cls == 'Model':
            return c.taken > sp.pkg.exports[i].size
        if cls in TEXTURES + ('StaticMesh', 'Level') or cls in NATIVE_ENDS:
            return True
        return cls not in NATIVE and len(c.data) >= self.STRONG

    def recognise(self, p):
        """An export at p the queue did not name, by its data: (package, index, Cut) or None."""
        d = self.d
        for sp in self.packages:
            pkg = sp.pkg
            if sp.header.start > p:
                continue
            for flags in (0, ue2fmt.RF_HasStack):
                head = self.head_at(sp, flags, p)
                if head is None:
                    continue
                found = None
                for i in sp.by_size(head, flags) if head >= self.STRONG else ():
                    if i not in sp.cuts:
                        c = self.cut(sp, i, p, pieced=False)
                        if c is not None:
                            found = (sp, i, c)
                            break
                if found is None and not flags:
                    found = self._by_offset(sp, p, head)
                if found is not None:
                    self.recognised.append((sp.name, found[1]))
                    return found
        return None

    def _by_offset(self, sp, p, head):
        """A static mesh or a texture at p, named by the file offset its first lazy array's SeekPos gives."""
        d = self.d
        pkg = sp.pkg
        v = None
        try:
            if primitive_ok(d, p + head, self.end):
                k, _ = staticmesh_layout(d, p + head, self.end, pkg.profile)
                v, = struct.unpack_from('<i', d, k)
                cls = ('StaticMesh',)
        except (FormatError, struct.error):
            v = None
        if v is None:
            try:
                r = Reader(d, p + head, self.end)
                if not 0 < r.index() <= 16:
                    return None
                v = r.i32()
                cls = TEXTURES
            except FormatError:
                return None
        i = sp.at_offset(v)
        if i is None or i in sp.cuts or pkg.export_class(i) not in cls:
            return None
        c = self.cut(sp, i, p)
        return None if c is None else (sp, i, c)


def level_tail(d, at, end, pkg):
    """The end of ULevel::Serialize's data after the actors, from its URL at d[at] (FURL: protocol, host, map,
    portal, options, port, valid), the Model (which must be one), ApproxTime, FirstDeleted, the 16 text blocks
    and the travel info; None when that does not parse."""
    prof = pkg.profile
    try:
        r = Reader(d, at, end)
        for _ in range(4):
            _skip_fstring(r, pkg)
        for _ in range(prof.read_index(r)):
            _skip_fstring(r, pkg)
        r.take(8)
        model = prof.read_index(r)
        if not 0 < model <= len(pkg.exports) or pkg.export_class(model - 1) != 'Model':
            return None
        r.take(4)
        for _ in range(17):
            prof.read_index(r)
        for _ in range(2 * prof.read_index(r)):
            _skip_fstring(r, pkg)
        return r.p
    except FormatError:
        return None


def level_model_ref(data, flags, pkg):
    """ULevel::Serialize's Model reference."""
    return level_refs(pkg, data, flags)[1]


def _skip_fstring(r, pkg):
    n = r.index() if pkg.profile.family == 'ue2-ut' else r.i32()
    r.take(n if n >= 0 else -2 * n)


# ---------------------------------------------------------------------------------------------------------------
# Streams and their packages
# ---------------------------------------------------------------------------------------------------------------
class StreamResult:
    """What one stream gave: its packages (name -> StreamPackage), the bytes matched, left unexplained."""

    def __init__(self, path, stream, replay):
        self.path, self.stream, self.replay = path, stream, replay
        self.packages = {sp.name: sp for sp in replay.packages}


def is_known(known, d, h):
    """Whether a header in stream d is a known package's (its GUID and its summary and names)."""
    name = known.guids.get(h.pkg.guid)
    if name is None:
        return False
    data, _ = known.packages[name]
    return data[:h.names_end] == d[h.start:h.start + h.names_end]


def read_stream(path, known):
    """Cut a stream into its packages (StreamResult)."""
    s = xlin.Stream(path)
    d = s.data
    headers = find_headers(d, s.start, s.end)
    if not headers:
        raise FormatError('%s: no package in the stream' % path)
    items = s.items()

    def names(h):
        """The archive path of a package from the directory: the item whose size the summary's export table
        offset plus the export table's length gives."""
        pkg = h.pkg
        prof = pkg.profile
        table = sum(len(prof.pack_export(e.cls, e.sup, e.pkg, e.name, e.flags, e.size, e.offset))
                    for e in pkg.exports)
        r = Reader(d, h.start)
        counts = ue2fmt.read_summary(r)[3]
        size = counts[3] + table
        match = [it[0] for it in items if it[2] == size]
        if len(match) == 1:
            return match[0]
        root = [nm for nm, _ in pkg.names]
        return '?%d:%s' % (size, s.url or root[0])
    packages = [StreamPackage(h, names(h)) for h in headers if not is_known(known, d, h)]
    replay = Replay(d, s.start, s.end, known, packages, headers).run()
    return StreamResult(path, s, replay)


def main(argv):
    if len(argv) < 2:
        print(__doc__.strip())
        return 2
    known = Known()
    with xumd.Archive(argv[0]) as a:
        for it in a.items:
            known.add(it[0], a.read(it))
    for path in argv[1:]:
        res = read_stream(path, known)
        rp = res.replay
        print('%s: %d recorded bytes, %d known, %d unexplained in %d spans, %d missing' % (
            path, res.stream.end - res.stream.start, rp.matcher.bytes, sum(b - a for a, b in rp.unexplained),
            len(rp.unexplained), len(rp.missing)))
        for name, sp in res.packages.items():
            runtime = [i for i, e in enumerate(sp.pkg.exports) if e.runtime() and e.size]
            print('  %s: %d of %d loadable exports, %d bytes' % (name, len(sp.cuts), len(runtime),
                                                                 sum(c.taken for c in sp.cuts.values())))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
