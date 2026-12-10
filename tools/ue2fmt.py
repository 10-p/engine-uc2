#!/usr/bin/env python3
"""ue2fmt.py: the package formats of Unreal Engine 2 games, one profile per (package version, licensee). Standard
library only.

    import ue2fmt
    prof = ue2fmt.profile(version, licensee)
    names, imports, exports = prof.read_tables(data, counts)        # a package file's tables
    for tag in ue2fmt.tags(pkg, data, flags):                        # an export's tagged properties
        print(tag.name(pkg), tag.type, tag.size)

A profile reads and writes the summary's tables and knows how an export's data starts: the state frame of an object
with a stack, then the tagged properties (Core/Src/UnClass.cpp, FPropertyTag<<). The profiles:

  ue2-151   Unreal Championship 2 (version 151; licensee 0 the PC format, 1 the Xbox format). Names: i32 length
            with the NUL, the bytes, u32 flags. Imports: i32 class package, i32 class name, i16 package, i32 name.
            Exports: five i16 (class, super, super, package, package), i32 name, u32 flags, i32 size, i32 offset.
            Object and name indices in export data are i32. A tag is u8 kind (0: by name, 1: by property object),
            i32 name or object, the info byte, an i32 struct name (by name, structs), the size, the array index;
            the stream ends with the name None (kind 0) or a null object (kind 1). State frame: i32 node, i32 state
            node, 8 bytes probe mask, 2 bytes latent action, i32 code offset when node is set.
  ue2-ut    Unreal Tournament 2003 and its Xbox branch (versions below 145): Unreal Championship (119/30) and
            UT2003 (119, 120/28). Names: an FString (compact length with the NUL, then the bytes) and u32 flags;
            Unreal Championship (version 119, licensees 28 and 30) writes an i16 length without the NUL, the
            bytes and the NUL instead. Imports: compact class
            package, compact class name, i32 package, compact name. Exports: compact class, compact super, i32
            package, compact name, u32 flags, compact size, compact offset. Object and name indices in export data
            are compact indices. A tag is the compact name (None ends the stream), the info byte, the compact struct
            name (structs), the size, the array index. State frame: compact node, compact state node, u64 probe
            mask, u32 latent action, compact code offset when node is set.

Both families keep the summary's layout: tag, u16 version, u16 licensee, u32 flags, the six table counts and offsets,
the GUID, the generations.
"""
import struct

TAG = 0x9E2A83C1
RF_HasStack = 0x02000000

# Property types (UnClass.cpp, EName order): the info byte's low four bits.
BYTE, INT, BOOL, FLOAT, OBJECT, NAME, STRING, CLASS, ARRAY, STRUCT, VECTOR, ROTATOR, STR, MAP, FIXED = range(1, 16)
SIZE_CODES = {0x00: 1, 0x10: 2, 0x20: 4, 0x30: 12, 0x40: 16}


class FormatError(Exception):
    pass


class Reader:
    """Little-endian cursor over bytes."""

    def __init__(self, data, pos=0, end=None):
        self.d = data
        self.p = pos
        self.end = len(data) if end is None else min(end, len(data))

    def take(self, n):
        if n < 0 or self.p + n > self.end:
            raise FormatError('read past end (%d+%d > %d)' % (self.p, n, self.end))
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u8(self):
        return self.take(1)[0]

    def i16(self):
        return struct.unpack('<h', self.take(2))[0]

    def u16(self):
        return struct.unpack('<H', self.take(2))[0]

    def i32(self):
        return struct.unpack('<i', self.take(4))[0]

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def f32(self):
        return struct.unpack('<f', self.take(4))[0]

    def index(self):
        """FCompactIndex before version 145: sign and 6 bits, then 7 bits per byte while the high bit is set."""
        b0 = self.u8()
        v = b0 & 0x3F
        if b0 & 0x40:
            shift = 6
            while True:
                b = self.u8()
                v |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
                if shift > 27:
                    raise FormatError('compact index longer than five bytes at %d' % self.p)
        return -v if b0 & 0x80 else v

    def count(self, limit=1 << 26):
        n = self.i32()
        if n < 0 or n > limit:
            raise FormatError('bad array count %d at %d' % (n, self.p - 4))
        return n


def pack_index(v):
    """An FCompactIndex."""
    a = abs(v)
    out = bytearray([(0x80 if v < 0 else 0) | (a & 0x3F) | (0x40 if a >= 0x40 else 0)])
    a >>= 6
    while a:
        out.append((a & 0x7F) | (0x80 if a >= 0x80 else 0))
        a >>= 7
    return bytes(out)


class Tag:
    """One tagged property: where its parts are in the data and what the info byte says."""
    __slots__ = ('start', 'last', 'byref', 'key', 'key_at', 'info', 'type', 'struct', 'struct_at', 'size', 'index',
                 'value_at', 'end')

    def name(self, pkg):
        """The property's name (a tag by property object names the object)."""
        return pkg.ref_path(self.key).rsplit('.', 1)[-1] if self.byref else pkg.name(self.key)

    @property
    def bool_value(self):
        return bool(self.info & 0x80)


class Profile:
    """A package format. version and licensee are the summary's."""
    family = ''

    def __init__(self, version, licensee):
        self.version, self.licensee = version, licensee

    def __repr__(self):
        return '%s(%d/%d)' % (self.family, self.version, self.licensee)

    # -- tags
    def _size_and_index(self, r, t, info):
        sz = SIZE_CODES.get(info & 0x70)
        if sz is None:
            sz = {0x50: r.u8, 0x60: r.u16, 0x70: r.i32}[info & 0x70]()
        t.size = sz
        t.index = 0
        if info & 0x80 and t.type != BOOL:
            b = r.u8()
            if b & 0x80 == 0:
                t.index = b
            elif b & 0xC0 == 0x80:
                t.index = ((b & 0x7F) << 8) | r.u8()
            else:
                c = r.take(3)
                t.index = ((b & 0x3F) << 24) | (c[0] << 16) | (c[1] << 8) | c[2]
        t.value_at = r.p
        t.end = r.p + (0 if t.type == BOOL else sz)


class ProfileUC2(Profile):
    """Unreal Championship 2, version 151 (see the module's header)."""
    family = 'ue2-151'
    index_size = 4

    def read_index(self, r):
        return r.i32() if self.version >= 145 else r.index()

    def pack_ref(self, v):
        return struct.pack('<i', v)

    def read_names(self, r, n):
        out = []
        for _ in range(n):
            ln = r.count(4096) if self.version >= 145 else r.index()
            s = r.take(ln)
            out.append((s[:-1].decode('latin-1'), r.u32()))
        return out

    def read_imports(self, r, n):
        out = []
        for _ in range(n):
            cp, cn = self.read_index(r), self.read_index(r)
            pk = r.i16() if self.version >= 150 else r.i32()
            on = self.read_index(r)
            out.append((cp, cn, pk, on))
        return out

    def read_exports(self, r, n):
        """[(class, super, package, name, flags, size, offset)]."""
        out = []
        for _ in range(n):
            if self.version >= 150:
                # three SWORD fields written as two 32-bit indices and a 16-bit one, overlapping
                h = struct.unpack('<5h', r.take(10))
                cls, sup, pkg = h[0], h[2], h[4]
            else:
                cls, sup, pkg = self.read_index(r), self.read_index(r), r.i32()
            nm, fl = self.read_index(r), r.u32()
            sz = self.read_index(r)
            off = self.read_index(r) if sz else 0
            out.append((cls, sup, pkg, nm, fl, sz, off))
        return out

    def pack_name(self, s, flags):
        b = s.encode('latin-1') + b'\0'
        return struct.pack('<i', len(b)) + b + struct.pack('<I', flags)

    def pack_import(self, cp, cn, pk, on):
        return struct.pack('<iihi', cp, cn, pk, on)

    def pack_export(self, cls, sup, pkg, name, flags, size, offset):
        out = struct.pack('<5h', cls, sup, sup, pkg, pkg) + struct.pack('<iIi', name, flags, size)
        return out + struct.pack('<i', offset) if size else out

    def skip_frame(self, r, flags, pkg=None, strict=False):
        """The state frame (RF_HasStack): node, state node, probe mask, latent action, code offset."""
        if flags & RF_HasStack:
            node, state = r.i32(), r.i32()
            if strict and not (-len(pkg.imports) <= node <= len(pkg.exports)
                               and -len(pkg.imports) <= state <= len(pkg.exports)):
                raise FormatError('state frame refers outside the tables')
            r.take(10)
            if node:
                r.i32()

    def tag(self, r, pkg, none, strict=False):
        """The tag at r (r moves to its value); last is set on the stream's terminator. none: the name None's index.
        strict: the name or property object is checked against pkg's tables."""
        t = Tag()
        t.start = r.p
        kind = r.u8()
        if strict and kind not in (0, 1):
            raise FormatError('tag kind %d' % kind)
        t.key_at = r.p
        t.key = r.i32()
        t.byref = kind != 0
        if strict and (not t.byref and not 0 <= t.key < len(pkg.names)
                       or t.byref and t.key != 0 and not -len(pkg.imports) <= t.key < 0):
            raise FormatError('tag key %d outside the tables' % t.key)
        t.last = not t.byref and t.key == none or t.byref and t.key == 0
        if t.last:
            t.end = r.p
            return t
        info = t.info = r.u8()
        t.type = info & 0x0F
        t.struct = t.struct_at = None
        if not t.byref and t.type == STRUCT:
            t.struct_at = r.p
            t.struct = r.i32()
        self._size_and_index(r, t, info)
        return t


class ProfileUT(Profile):
    """Unreal Tournament 2003's family (see the module's header)."""
    family = 'ue2-ut'

    def __init__(self, version, licensee):
        Profile.__init__(self, version, licensee)
        # Unreal Championship's engine (version 119 from licensee 28) writes i16 name lengths, a 16-bit ArrayDim
        # in its properties, and struct values binary (UStruct::SerializeBin) inside tags
        self.short_names = version == 119 and licensee >= 28
        self.binary_structs = self.short_names

    def read_index(self, r):
        return r.index()

    def pack_ref(self, v):
        return pack_index(v)

    def read_names(self, r, n):
        out = []
        for _ in range(n):
            if self.short_names:
                ln = r.i16()
                if ln < 0:
                    raise FormatError('bad name length %d' % ln)
                s = r.take(ln + 1)
            else:
                ln = r.index()
                if not 0 < ln <= 1024:
                    raise FormatError('bad name length %d' % ln)
                s = r.take(ln)
            if s[-1:] != b'\0':
                raise FormatError('name without its NUL at %d' % r.p)
            out.append((s[:-1].decode('latin-1'), r.u32()))
        return out

    def read_imports(self, r, n):
        return [(r.index(), r.index(), r.i32(), r.index()) for _ in range(n)]

    def read_exports(self, r, n):
        out = []
        for _ in range(n):
            cls, sup, pkg = r.index(), r.index(), r.i32()
            nm, fl = r.index(), r.u32()
            sz = r.index()
            off = r.index() if sz else 0
            out.append((cls, sup, pkg, nm, fl, sz, off))
        return out

    def pack_name(self, s, flags):
        b = s.encode('latin-1')
        if self.short_names:
            return struct.pack('<h', len(b)) + b + b'\0' + struct.pack('<I', flags)
        return pack_index(len(b) + 1) + b + b'\0' + struct.pack('<I', flags)

    def pack_import(self, cp, cn, pk, on):
        return pack_index(cp) + pack_index(cn) + struct.pack('<i', pk) + pack_index(on)

    def pack_export(self, cls, sup, pkg, name, flags, size, offset):
        out = pack_index(cls) + pack_index(sup) + struct.pack('<i', pkg) + pack_index(name) + \
            struct.pack('<I', flags) + pack_index(size)
        return out + pack_index(offset) if size else out

    def skip_frame(self, r, flags, pkg=None, strict=False):
        if flags & RF_HasStack:
            node, state = r.index(), r.index()
            if strict and not (-len(pkg.imports) <= node <= len(pkg.exports)
                               and -len(pkg.imports) <= state <= len(pkg.exports)):
                raise FormatError('state frame refers outside the tables')
            r.take(12)
            if node:
                r.index()

    def tag(self, r, pkg, none, strict=False):
        t = Tag()
        t.start = r.p
        t.key_at = r.p
        t.key = r.index()
        t.byref = False
        if strict and not 0 <= t.key < len(pkg.names):
            raise FormatError('tag name %d outside the names' % t.key)
        t.last = t.key == none
        if t.last:
            t.end = r.p
            return t
        info = t.info = r.u8()
        t.type = info & 0x0F
        t.struct = t.struct_at = None
        if t.type == STRUCT:
            t.struct_at = r.p
            t.struct = r.index()
        self._size_and_index(r, t, info)
        return t


_PROFILES = {}


def profile(version, licensee):
    """The profile of a package with this summary."""
    key = (version, licensee)
    if key not in _PROFILES:
        if version >= 145:
            _PROFILES[key] = ProfileUC2(version, licensee)
        elif 100 <= version < 145:
            _PROFILES[key] = ProfileUT(version, licensee)
        else:
            raise FormatError('no format profile for package version %d, licensee %d' % (version, licensee))
    return _PROFILES[key]


UC2 = profile(151, 0)


def read_summary(r):
    """(version, licensee, flags, (name count, name offset, export count, export offset, import count, import
    offset), guid, generations) of the summary at r."""
    tag, ver, lic, flags = struct.unpack('<IHHI', r.take(12))
    if tag != TAG:
        raise FormatError('not a package')
    counts = struct.unpack('<6i', r.take(24))
    guid = r.take(16)
    gens = [struct.unpack('<ii', r.take(8)) for _ in range(r.count(1000))]
    return ver, lic, flags, counts, guid, gens


def pack_summary(version, licensee, flags, counts, guid, gens):
    return struct.pack('<IHHI', TAG, version, licensee, flags) + struct.pack('<6i', *counts) + guid + \
        struct.pack('<i', len(gens)) + b''.join(struct.pack('<ii', *g) for g in gens)


def tags(pkg, data, flags, pos=0, end=None, strict=False):
    """The state frame and the tagged properties of an export's data at pos, by pkg's profile: yields each Tag but
    the terminator; the generator's return value (StopIteration.value, or tags_end) is where the tags end."""
    prof = pkg.profile
    r = Reader(data, pos, end)
    prof.skip_frame(r, flags, pkg, strict)
    none = pkg.none_index()
    while True:
        t = prof.tag(r, pkg, none, strict)
        if t.last:
            return r.p
        if t.type != BOOL:
            r.take(t.size)
        yield t


def tags_end(pkg, data, flags, pos=0, end=None, strict=False):
    """Where the state frame and the tags of the data at pos end."""
    it = tags(pkg, data, flags, pos, end, strict)
    while True:
        try:
            next(it)
        except StopIteration as stop:
            return stop.value
