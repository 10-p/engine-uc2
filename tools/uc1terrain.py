#!/usr/bin/env python3
"""uc1terrain.py: the textures an Unreal Championship terrain reads, given the arrays its map's stream holds for them.
Standard library only.

A terrain's textures (the heightmap, each layer's alpha map, the decoration layers' maps) are lazy arrays the Xbox read
after the level loaded, back to back with the other textures it read then: a stream gives their bytes, not which
texture each array is. Their lengths are often equal (a 128x128 G16 heightmap and a 256x256 DXT1 mip are both 32768
bytes, every 128x128 alpha map 65536), so the order of the reads decides, and two passes of the Xbox read them in an
order its code fixes:

  precache  ATerrainInfo's material precache (TU 0x001af100), when the level is precached: for each of the 32
            layers its AlphaMap, then its Texture; for each decoration layer its ScaleMap, DensityMap, ColorMap and
            StaticMesh (the static mesh's materials); then the TerrainMap and the VertexLightMap. A texture reads
            its Detail first, then each of its mips (an empty mip is read as its count alone), then its
            animation's next frames, and a Cubemap its faces; a texture already loaded is not read again.
  update    ATerrainInfo::Update (TU 0x001b8180), on the terrain's first render: PrecomputeLayerWeights
            (TU 0x001ae230) reads mip 0 of the AlphaMap of layers 1 on (up to the first layer without a Texture or
            an AlphaMap), UpdateVertices (TU 0x001b0510) the TerrainMap's, then at its end each of those layers'
            AlphaMap's, of which only layer 0's is not loaded yet.

The heightmap needs no order: a TerrainInfo keeps the Vertices UpdateVertices made from it when the map was saved,
(vertex - ToHeightmap's origin) along ToHeightmap's axes is (x, y, height), so its pixels are known exactly and are
found in the stream by their bytes. Each place of the heightmap anchors a pass: the precache pass is a run of lazy
arrays that ends with the heightmap, walked forward in the order above, the shipped textures' arrays known by their
bytes and the map's by their lengths; the update pass is the alpha maps just before the heightmap and the one just
after it. The precache pass places a terrain's textures; the update pass checks it, and places them where the
stream holds no precache pass. The cut placed such arrays by their lengths in load order: a texture of the map it gave
an array that is now a terrain texture's takes the array that terrain texture had, so each array stays one texture's.

    import uc1terrain
    got, lines = uc1terrain.place(pkg, stream_bytes, packages, types, gaps)
        pkg       the map (uc2xpkg.Package, each export's data as cut)
        packages  package name (lower case) -> uc2xpkg.Package, for the textures and static meshes it imports
        types     ue2lin.Types with Core.u's and Engine.u's structs (engine_types)
        gaps      {export: [(mip, bytes the stream skipped)]} of the map's textures whose mips the cut left empty
        got       {texture export: [(pixels, the 10 bytes of sizes)] per mip}, the textures whose mips change
        lines     the report, one line per terrain and per other texture that changes

  tools/uc1terrain.py check <game folder> <stream.lin>            what each pass gives, against the map's textures
  tools/uc1terrain.py fix <game folder> <stream.lin> <out.ut2>    the map with its terrain's textures placed
(the map is <game folder>/Maps/<the stream's map>.ut2; its imports are looked for in the game folder.)
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ue2fmt    # noqa: E402
import ue2lin    # noqa: E402
import uc2xpkg   # noqa: E402
import xlin      # noqa: E402
from ue2fmt import FormatError, Reader, pack_index  # noqa: E402

G16, P8 = 10, 0
LAYERS = 32
# materials whose precache is that of the materials they name
MATERIALS = {'Shader', 'Combiner', 'FinalBlend', 'Modifier', 'ColorModifier', 'TexModifier', 'TexPanner',
             'TexRotator', 'TexScaler', 'TexOscillator', 'TexEnvMap', 'TexMatrix', 'TexCoordSource',
             'VariableTexPanner', 'MaterialSwitch', 'MaterialSequence', 'OpacityModifier'}
WINDOW = 32 << 20       # how far before a heightmap's place a precache pass is looked for


class Unit:
    """One texture of a pass: what the stream reads for it. key: what makes it loaded once; items: the arrays, each
    bytes (a known texture's mip) or an int (the length of a map texture's mip); export: the map's texture export
    the items fill, or None."""
    __slots__ = ('key', 'items', 'export', 'name')

    def __init__(self, key, items, export=None, name=''):
        self.key, self.items, self.export, self.name = key, items, export, name


def find_export(pkg, path):
    low = path.lower()
    for i in range(len(pkg.exports)):
        if pkg.export_path(i).lower() == low:
            return i
    return None


def resolve(pkg, ref, packages):
    """(package, export index) of a reference: the map's own export, or an import found in its package."""
    if ref > 0:
        return pkg, ref - 1
    if ref == 0:
        return None
    parts = pkg.ref_path(ref).split('.')
    other = packages.get(parts[0].lower())
    if other is None:
        return None
    i = find_export(other, '.'.join(parts[1:]))
    return None if i is None else (other, i)


def tag_values(pkg, data, flags):
    """{property name (lower case): [Tag]}."""
    out = {}
    for t in ue2fmt.tags(pkg, data, flags):
        out.setdefault(t.name(pkg).lower(), []).append(t)
    return out


def texture_mips(pkg, i, data=None):
    """(tags end, [(pixels, sizes)]) of a texture export."""
    e = pkg.exports[i]
    data = e.data if data is None else data
    head = ue2fmt.tags_end(pkg, data, e.flags)
    return head, ue2lin.texture_mips(data, head)


def count_of(gap):
    """The array length a skipped lazy array of gap bytes (compact count and bytes) had."""
    for clen in range(1, 6):
        n = gap - clen
        if n >= 0 and len(pack_index(n)) == clen:
            return n
    return None


def is_texture(pkg, i):
    return pkg.export_class(i) in ue2lin.TEXTURES


class Terrain:
    """A TerrainInfo's references and the heightmap its Vertices give."""

    def __init__(self, pkg, i, types):
        e = pkg.exports[i]
        self.index = i
        self.name = pkg.export_path(i)
        prof = pkg.profile
        tv = tag_values(pkg, e.data, e.flags)
        self.terrainmap = self.vertexlightmap = 0
        self.layers = [(0, 0)] * LAYERS          # (Texture, AlphaMap)
        self.decos = []                           # (ScaleMap, DensityMap, ColorMap, StaticMesh)
        for name, ts in tv.items():
            t = ts[0]
            if name in ('terrainmap', 'vertexlightmap') and t.type == ue2fmt.OBJECT:
                setattr(self, name, prof.read_index(Reader(e.data, t.value_at, t.end)))
            elif name == 'layers' and t.type == ue2fmt.STRUCT:
                f = types.field('terraininfo', 'layers')
                for t in ts:
                    refs = dict(types.named_refs(f[3], Reader(e.data, t.value_at, t.end), prof,
                                                 ('texture', 'alphamap')))
                    if 0 <= t.index < LAYERS:
                        self.layers[t.index] = (refs.get('texture', 0), refs.get('alphamap', 0))
            elif name == 'decolayers' and t.type == ue2fmt.ARRAY:
                f = types.field('terraininfo', 'decolayers')
                v = Reader(e.data, t.value_at, t.end)
                for _ in range(v.index()):
                    refs = dict(types.named_refs(f[4][3], v, prof, ('scalemap', 'densitymap', 'colormap',
                                                                     'staticmesh')))
                    self.decos.append(tuple(refs.get(k, 0) for k in ('scalemap', 'densitymap', 'colormap',
                                                                      'staticmesh')))
        # native data: Sectors, Vertices, SectorsX/Y, FaceNormals, ToWorld, ToHeightmap, HeightmapX/Y
        r = Reader(e.data, ue2fmt.tags_end(pkg, e.data, e.flags))
        for _ in range(r.index()):
            r.index()
        n = r.index()
        self.vertices = struct.unpack('<%df' % (3 * n), r.take(12 * n))
        r.take(8)
        r.take(24 * r.index())
        r.take(48)
        self.to_heightmap = struct.unpack('<12f', r.take(48))
        self.hx, self.hy = r.i32(), r.i32()

    def heightmap(self, fmt, usize, vsize):
        """The heightmap's mip 0 as the Vertices give it, or None (no vertices for the whole map, a vertex off the
        grid, a height out of range or, for a P8 heightmap, not a multiple of 256)."""
        if (usize, vsize) != (self.hx, self.hy) or len(self.vertices) < 3 * usize * vsize or fmt not in (G16, P8):
            return None
        o, ax, ay, az = (self.to_heightmap[k:k + 3] for k in (0, 3, 6, 9))
        out = bytearray()
        v = self.vertices
        for y in range(vsize):
            for x in range(usize):
                k = 3 * (x + y * usize)
                p = (v[k] - o[0], v[k + 1] - o[1], v[k + 2] - o[2])
                gx = p[0] * ax[0] + p[1] * ax[1] + p[2] * ax[2]
                gy = p[0] * ay[0] + p[1] * ay[1] + p[2] * ay[2]
                h = round(p[0] * az[0] + p[1] * az[1] + p[2] * az[2])
                if abs(gx - x) > 0.01 or abs(gy - y) > 0.01 or not 0 <= h <= 65535:
                    return None
                if fmt == G16:
                    out += struct.pack('<H', h)
                elif h & 0xFF:
                    return None
                else:
                    out.append(h >> 8)
        return bytes(out)


class Passes:
    """The passes of one map's terrains over its stream."""

    def __init__(self, pkg, d, packages, gaps):
        self.pkg, self.d, self.packages, self.gaps = pkg, d, packages, gaps
        self.units = {}
        self.known = set()      # the arrays of the shipped textures a pass reads: never a map texture's

    def item(self, p):
        """(count, where the bytes start) of the lazy array read at p, or None."""
        try:
            r = Reader(self.d, p)
            n = r.index()
        except FormatError:
            return None
        if n < 0 or r.p + n > len(self.d):
            return None
        return n, r.p

    def map_lengths(self, i):
        """The lengths of a map texture's mips (a mip the cut left empty by the stream's skipped bytes)."""
        _, mips = texture_mips(self.pkg, i)
        skipped = dict(self.gaps.get(i, ()))
        out = []
        for k, (pixels, _) in enumerate(mips):
            out.append(count_of(skipped[k]) if not pixels and k in skipped else len(pixels))
        return out

    def texture_units(self, owner, i, depth=0):
        """The units a texture's precache reads (TU 0x001bc100): its frame's, then each next frame's of its
        animation (AnimNext) up to one already read in this precache (the frame it started from); a Cubemap's
        (TU 0x001bd200) then reads each of its faces'."""
        key = (id(owner), i)
        if key in self.units:
            return self.units[key]
        out = self.frame_units(owner, i, depth)
        seen = {key}
        cur = (owner, i)
        while out is not None:
            nxt = self.anim_next(*cur)
            if nxt is None or (id(nxt[0]), nxt[1]) in seen:
                break
            seen.add((id(nxt[0]), nxt[1]))
            more = self.frame_units(nxt[0], nxt[1], depth)
            out = None if more is None else out + more
            cur = nxt
        if out is not None and owner.export_class(i) == 'Cubemap' and depth < 4:
            for face in self.faces(owner, i):
                more = self.texture_units(face[0], face[1], depth + 1)
                if more is None:
                    out = None
                    break
                out = out + more
        self.units[key] = out
        return out

    def faces(self, owner, i):
        """(package, export) of each face of a Cubemap, in index order."""
        e = owner.exports[i]
        out = []
        try:
            for t in sorted(tag_values(owner, e.data, e.flags).get('faces', ()), key=lambda t: t.index):
                got = resolve(owner, owner.profile.read_index(Reader(e.data, t.value_at, t.end)), self.packages)
                if got and is_texture(*got):
                    out.append(got)
        except FormatError:
            pass
        return out

    def anim_next(self, owner, i):
        """(package, export) of a texture's AnimNext, or None."""
        e = owner.exports[i]
        try:
            tv = tag_values(owner, e.data, e.flags)
            if 'animnext' not in tv:
                return None
            t = tv['animnext'][0]
            got = resolve(owner, owner.profile.read_index(Reader(e.data, t.value_at, t.end)), self.packages)
        except FormatError:
            return None
        return got if got and is_texture(*got) else None

    def frame_units(self, owner, i, depth):
        """The units one texture reads: its Detail's, then its own (its mips)."""
        key = (id(owner), i)
        out = []
        if owner is self.pkg:
            out.append(Unit(key, self.map_lengths(i), i, owner.export_path(i)))
        else:
            e = owner.exports[i]
            try:
                tv = tag_values(owner, e.data, e.flags)
                if 'detail' in tv and depth < 4:
                    t = tv['detail'][0]
                    got = resolve(owner, owner.profile.read_index(Reader(e.data, t.value_at, t.end)), self.packages)
                    if got and is_texture(*got):
                        out += self.texture_units(got[0], got[1], depth + 1)
                _, mips = texture_mips(owner, i)
            except FormatError:
                mips = None
            if mips is None:
                out = None
            else:
                out.append(Unit(key, [pixels for pixels, _ in mips], None, owner.export_path(i)))
                self.known.update(pixels for pixels, _ in mips if len(pixels) >= 64)
        return out

    def material_units(self, ref, owner=None, depth=0):
        """The units a material reference's precache reads: a texture's, or for another material (a Shader, a
        FinalBlend, a modifier) those of the materials its properties name, in their order; None when one is not
        found."""
        got = resolve(owner or self.pkg, ref, self.packages)
        if got is None:
            return None
        if is_texture(*got):
            return self.texture_units(*got)
        mp, i = got
        if mp.export_class(i) not in MATERIALS or depth > 4:
            return None
        e = mp.exports[i]
        out = []
        try:
            for t in ue2fmt.tags(mp, e.data, e.flags):
                if t.type != ue2fmt.OBJECT:
                    continue
                sub = mp.profile.read_index(Reader(e.data, t.value_at, t.end))
                inner = resolve(mp, sub, self.packages)
                if inner is None or not (is_texture(*inner) or inner[0].export_class(inner[1]) in MATERIALS):
                    continue
                units = self.material_units(sub, mp, depth + 1)
                if units is None:
                    return None
                out += units
        except FormatError:
            return None
        return out

    def mesh_units(self, ref):
        """A static mesh's precache: each of its materials' textures; None when not known."""
        got = resolve(self.pkg, ref, self.packages)
        if got is None or got[0].export_class(got[1]) != 'StaticMesh':
            return None
        owner, i = got
        e = owner.exports[i]
        out = []
        try:
            for t in ue2fmt.tags(owner, e.data, e.flags):
                if t.name(owner).lower() != 'materials' or t.type != ue2fmt.ARRAY:
                    continue
                r = Reader(e.data, t.value_at, t.end)
                for _ in range(r.index()):
                    r.u8()      # EnableCollision (UStaticMesh's C++ struct: the bool, then the material)
                    units = self.material_units(owner.profile.read_index(r), owner)
                    if units is None:
                        return None
                    out += units
        except FormatError:
            return None
        return out

    def matches(self, unit, p):
        """Where the unit's arrays read from p end, or None."""
        for want in unit.items:
            got = self.item(p)
            if got is None:
                return None
            n, at = got
            if isinstance(want, int):
                if n != want or self.d[at:at + n] in self.known:
                    return None
            elif n != len(want) or self.d[at:at + n] != want:
                return None
            p = at + n
        return p

    def precache_units(self, t, hm_unit):
        """The units of a terrain's precache pass in the order TU 0x001af100 reads them; None when one is not known."""
        seq = []
        for tex, alpha in t.layers:
            for ref in (alpha, tex):
                if ref:
                    units = self.material_units(ref)
                    if units is None:
                        return None
                    seq += units
        for scale, density, color, mesh in t.decos:
            for ref in (scale, density, color):
                if ref:
                    units = self.material_units(ref)
                    if units is None:
                        return None
                    seq += units
            if mesh:
                units = self.mesh_units(mesh)
                if units is None:
                    return None
                seq += units
        return seq + [hm_unit]

    def align(self, seq, start, h, hm_unit):
        """The precache pass read from start to the heightmap at h: {map texture export: its arrays' places}, or None
        when the units do not account for every array in between."""
        p = start
        loaded = set()
        got = {}
        for u in seq:
            if u.key in loaded:
                continue
            loaded.add(u.key)
            if u is hm_unit:
                return got if p == h and self.matches(u, p) is not None else None
            end = self.matches(u, p)
            if end is None:
                continue        # loaded before the pass: not read again
            if u.export is not None:
                got[u.export] = self.places(u, p)
            p = end
            if p > h:
                return None
        return None

    def places(self, unit, p):
        out = []
        for _ in unit.items:
            n, at = self.item(p)
            out.append((at, n))
            p = at + n
        return out

    def chain_reaches(self, p, h):
        """Whether the lazy arrays read one after the other from p reach h exactly."""
        while p < h:
            got = self.item(p)
            if got is None:
                return False
            p = got[1] + got[0]
        return p == h

    def precache(self, t, seq, h, lo, hm_unit):
        """The earliest start in [lo, h) from which the precache pass's units account for every array up to the
        heightmap at h: (start, {export: places}), or None."""
        starts = set()
        for u in seq:
            if u is hm_unit:
                continue
            # the first array with bytes; the empty mips before it are one count byte each
            lead = next((k for k, w in enumerate(u.items) if isinstance(w, int) or w), None)
            if lead is None:
                continue
            first = u.items[lead]
            key = pack_index(first) if isinstance(first, int) else pack_index(len(first)) + first[:64]
            at = self.d.find(key, lo, h)
            while at >= 0:
                if at - lead >= lo:
                    starts.add(at - lead)
                at = self.d.find(key, at + 1, h)
        for s in sorted(starts):
            if self.chain_reaches(s, h):
                got = self.align(seq, s, h, hm_unit)
                if got is not None:
                    return s, got
        return None

    def update(self, t, h, hm_len):
        """The update pass around the heightmap read at h: {alpha map export: [place of mip 0]}, or None. Layers 1
        on up to the first without a Texture or an AlphaMap, each alpha map once, end where the heightmap starts;
        layer 0's follows the heightmap."""
        n = 0
        while n < LAYERS and t.layers[n][0] and t.layers[n][1]:
            n += 1
        if n < 2 or any(t.layers[k][1] <= 0 for k in range(n)):
            return None     # with layer 0 alone, nothing before the heightmap anchors the pass
        order = []
        for k in range(1, n):
            if t.layers[k][1] - 1 not in order:
                order.append(t.layers[k][1] - 1)
        got = {}
        x = h
        for i in reversed(order):
            want = self.map_lengths(i)[0]
            p = x - want - len(pack_index(want))
            if p < 0 or self.item(p) != (want, x - want):
                return None
            got[i] = [(x - want, want)]
            x = p
        first = t.layers[0][1] - 1
        if first not in got:
            after = h + len(pack_index(hm_len)) + hm_len
            want = self.map_lengths(first)[0]
            if self.item(after) != (want, after + len(pack_index(want))):
                return None
            got[first] = [(after + len(pack_index(want)), want)]
        return got


def place(pkg, d, packages, types, gaps=None):
    """The terrain textures of map pkg from its stream's bytes d (see the module's header): (got, lines)."""
    gaps = gaps or {}
    passes = Passes(pkg, d, packages, gaps)
    terrains = []
    for i in range(len(pkg.exports)):
        if pkg.export_class(i) == 'TerrainInfo' and pkg.exports[i].data:
            try:
                terrains.append(Terrain(pkg, i, types))
            except (FormatError, struct.error) as ex:
                terrains.append((pkg.export_path(i), ex))
    # every terrain's heightmap and where the stream reads it
    found = []
    for t in terrains:
        if isinstance(t, tuple):
            continue
        hm = t.terrainmap - 1
        if hm < 0 or not is_texture(pkg, hm):
            continue
        data = pkg.exports[hm].data
        tv = tag_values(pkg, data, pkg.exports[hm].flags)

        def number(name, default=None):
            if name not in tv:
                return default
            r = Reader(data, tv[name][0].value_at, tv[name][0].end)
            return r.u8() if tv[name][0].type == ue2fmt.BYTE else r.i32()
        pixels = t.heightmap(number('format', P8), number('usize'), number('vsize'))
        key = pack_index(len(pixels)) + pixels if pixels else None
        at, places = (d.find(key) if key else -1), []
        while at >= 0:
            places.append(at)
            at = d.find(key, at + 1)
        found.append((t, hm, pixels, places))
    ends = sorted(p + len(pack_index(len(px))) + len(px) for _, _, px, ps in found for p in ps)
    got = {}
    lines = []
    for t in terrains:
        if isinstance(t, tuple):
            lines.append('terrain %s: not read (%s)' % t)
    for t, hm, pixels, places in found:
        notes = []
        assign = {}         # export -> [(at, n)] per mip
        if pixels is None:
            notes.append('the Vertices do not give the heightmap %s' % pkg.export_path(hm))
        elif not places:
            notes.append('the stream does not hold the heightmap %s the Vertices give' % pkg.export_path(hm))
        else:
            assign[hm] = [(places[-1] + len(pack_index(len(pixels))), len(pixels))]
        hm_unit = Unit(('hm', hm), [pixels or b''], hm, pkg.export_path(hm))
        seq = passes.precache_units(t, hm_unit) if pixels and places else None
        pre = upd = None
        if pixels and places and seq is None:
            notes.append('the precache pass reads a material not known here')
        for h in reversed(places):
            if seq is not None and pre is None:
                lo = max([e for e in ends if e <= h] + [max(0, h - WINDOW)])
                got_pre = passes.precache(t, seq, h, lo, hm_unit)
                if got_pre is not None:
                    pre = (h, got_pre[0], got_pre[1])
            if upd is None:
                got_upd = passes.update(t, h, len(pixels))
                if got_upd is not None:
                    upd = (h, got_upd)
        how = []
        if pre:
            assign.update(pre[2])
            how.append('precache pass %d-%d' % (pre[1], pre[0]))
        if upd:
            differ = sorted(pkg.export_path(i) for i, at in upd[1].items() if pre and i in pre[2] and
                            [d[a:a + n] for a, n in pre[2][i]][:1] != [d[a:a + n] for a, n in at])
            if differ:
                notes.append('the update pass at %d disagrees on %s (the precache pass kept)' % (
                    upd[0], ', '.join(differ)))
            else:
                how.append('update pass at %d%s' % (upd[0], ' agrees' if pre else ''))
            if not pre:
                assign.update(upd[1])
        if pixels and places and not pre and not upd:
            notes.append('no pass of the stream accounts for its alpha maps (kept as cut)')
        changed, same = [], 0
        for i, at in sorted(assign.items()):
            head, mips = texture_mips(pkg, i)
            new = list(mips)
            for k, (a, n) in enumerate(at):         # from mip 0: all of them, or mip 0 alone
                new[k] = (d[a:a + n], mips[k][1])
            if new == mips:
                same += 1
            else:
                got[i] = new
                changed.append(pkg.export_path(i))
        lines.append('terrain %s: %s; %d textures confirmed, %d placed%s%s' % (
            t.name, ', '.join(how) or 'no pass found', same, len(changed),
            ' (%s)' % ', '.join(changed) if changed else '', ''.join('; ' + n for n in notes)))
    lines += swaps(pkg, got)
    return got, lines


def swaps(pkg, got):
    """The other textures of the map that the cut gave an array a terrain texture now has: each takes the array the
    terrain texture had (following the terrain's own exchanges), so that every array stays one texture's. Report
    lines; got gains those textures."""
    moved = {}          # an array a terrain texture now has -> the one it had
    for i, mips in got.items():
        _, old = texture_mips(pkg, i)
        for (new, _), (was, _) in zip(mips, old):
            if new != was and was:
                moved[new] = was
    taken = {pixels for mips in got.values() for pixels, _ in mips}
    used = set()
    for i in range(len(pkg.exports)):
        if i not in got and is_texture(pkg, i) and pkg.exports[i].data:
            used.update(pixels for pixels, _ in texture_mips(pkg, i)[1] if pixels)
    lines = []
    for i in range(len(pkg.exports)):
        if i in got or not is_texture(pkg, i) or not pkg.exports[i].data:
            continue
        head, mips = texture_mips(pkg, i)
        new = list(mips)
        for k, (pixels, sizes) in enumerate(mips):
            if pixels not in moved:
                continue
            free = pixels
            for _ in range(len(moved) + 1):
                if free not in moved:
                    break
                free = moved[free]
            if free in taken or free in used or len(free) != len(pixels):
                lines.append('%s mip %d holds a terrain texture\'s array and no free one replaces it' % (
                    pkg.export_path(i), k))
                continue
            new[k] = (free, sizes)
            used.add(free)
        if new != mips:
            got[i] = new
            lines.append('%s: the cut gave it a terrain texture\'s array; it takes the one the terrain texture had' % (
                pkg.export_path(i)))
    return lines


class FolderPackages(dict):
    """Package name (lower case) -> uc2xpkg.Package, loaded on first use: the package files below roots, the files
    given, and the packages extra builds ({name: function returning the package})."""

    EXTS = ('.utx', '.usx', '.u', '.ut2', '.uax', '.ukx')

    def __init__(self, roots, files=(), extra=None):
        dict.__init__(self)
        self.paths = {}
        self.extra = dict(extra or {})
        for root in roots:
            for dirpath, _, names in os.walk(root):
                for fn in sorted(names):
                    self._add(os.path.join(dirpath, fn))
        for path in files:
            self._add(path)

    def _add(self, path):
        base, ext = os.path.splitext(os.path.basename(path))
        if ext.lower() in self.EXTS:
            self.paths.setdefault(base.lower(), path)

    def get(self, name, default=None):
        if not dict.__contains__(self, name):
            if name in self.extra:
                got = self.extra[name]()
            else:
                path = self.paths.get(name)
                got = uc2xpkg.Package.load(path) if path else None
            dict.__setitem__(self, name, got)
        got = dict.get(self, name)
        return default if got is None else got


def engine_types(packages):
    """The script structs of Core.u and Engine.u (a TerrainInfo's layers and decoration layers), or None."""
    types = ue2lin.Types()
    for name in ('core', 'engine'):
        got = packages.get(name)
        if got is None:
            return None
        types.add(got)
    return types


def main(argv):
    if len(argv) < 4 or argv[1] not in ('check', 'fix') or (argv[1] == 'fix') != (len(argv) == 5):
        sys.exit(__doc__)
    root, lin = argv[2], argv[3]
    stream = xlin.Stream(lin)
    name = os.path.splitext(os.path.basename(stream.url.split('?')[0] if stream.url else lin))[0]
    path = uc2xpkg.find_ci(root, 'Maps/%s.ut2' % name) if hasattr(uc2xpkg, 'find_ci') else None
    if not path or not os.path.isfile(path):
        sys.exit('%s: no Maps/%s.ut2' % (root, name))
    pkg = uc2xpkg.Package.load(path)
    packages = FolderPackages([root])
    types = engine_types(packages)
    if types is None:
        sys.exit('%s: no System/Core.u and Engine.u' % root)
    got, lines = place(pkg, stream.data, packages, types)
    if lines:
        print('\n'.join('%s: %s' % (name, line) for line in lines))
    if argv[1] == 'fix' and not got:
        print('%s: nothing changes, %s not written' % (name, argv[4]))
    elif argv[1] == 'fix':
        with open(path, 'rb') as f:
            data = bytearray(f.read())
        for i, mips in got.items():
            e = pkg.exports[i]
            head, old = texture_mips(pkg, i)
            if [len(p) for p, _ in old] != [len(p) for p, _ in mips]:
                sys.exit('%s: %s changes size: not patched in place' % (name, pkg.export_path(i)))
            new, lazy = ue2lin.texture_data(e.data, head, mips)
            new = bytearray(new)
            for at in lazy:
                struct.pack_into('<i', new, at, struct.unpack_from('<i', new, at)[0] + e.offset)
            if len(new) != e.size or bytes(new[:head]) != e.data[:head]:
                sys.exit('%s: %s: the rebuilt export differs outside its mips' % (name, pkg.export_path(i)))
            data[e.offset:e.offset + e.size] = new
        with open(argv[4], 'wb') as f:
            f.write(data)
        print('%s: %d textures written to %s' % (name, len(got), argv[4]))


if __name__ == '__main__':
    main(sys.argv)
