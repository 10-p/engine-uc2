#!/usr/bin/env python3
"""uc1-lazycheck.py: the textures of an Unreal Championship game folder's maps whose mips the stream holds as arrays
of lengths other textures of the map share, and the placements a test proves wrong. Standard library only.

  tools/dev/uc1-lazycheck.py <game folder or asset tree> <stream folder>... [--map <Map>]...

A map's textures are rebuilt from its linear-load stream (cook-lin-packages.py): their mips are lazy arrays the Xbox
read when it precached the level, and the stream gives their bytes, not which texture each run of them is. Each
stream folder is searched for .lin files (the disc's System/, the downloadable content's packs); a stream is the
map its URL names. For every map:

  group <n> x <mip lengths>: <texture>@<where its run starts>, ...; <what decides>
          textures of the map whose mips have the same lengths, read in the stream: by length alone their runs
          could be any of them. What decides is the Xbox's order: the terrain passes (uc1terrain.py) for a terrain's
          textures, the sections pass (uc1precache.py) for the level's sections' textures, nothing known otherwise.
  FLAG <test> <texture>: ...     a placement a test proves wrong:
    run     its mips are not one run of the stream (a texture's precache, TU 0x001bc100, reads them one after the
            other)
    chain   a mip is not the mip above it scaled down (the mean colour of each 2x2 group of a DXT mip's 4x4 blocks
            against the block below it, relative to the mip's own contrast)
    order   the Xbox's order gives it another run (uc1terrain.py's passes, uc1precache.py's sections pass and
            its one free run for a texture whose mips are not one run)
    seams   the textures of a group on surfaces of the level's Model that meet (a sky box's faces) fit worse across
            their shared edges than with another assignment of the group's runs
  seams of <textures>: <difference> across <n> shared edges, <difference> with the best assignment
          the same test where it passes (the colour difference across the edges, in levels of 255).
Exit status 1 when a placement is flagged, 0 when none.
"""

import glob
import itertools
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import ue2fmt      # noqa: E402
import ue2lin      # noqa: E402
import uc1precache  # noqa: E402
import uc1terrain  # noqa: E402
import uc2xpkg     # noqa: E402
import xlin        # noqa: E402
from ue2fmt import FormatError, Reader  # noqa: E402

DXT1, DXT3, DXT5 = 3, 7, 8
CHAIN_LIMIT = 0.5       # a mip's mean block difference from the mip above, scaled down, over its own contrast
SEAM_RATIO = 1.5        # an assignment's seam difference over the best one's
SEAM_MIN = 3.0          # and by at least this much (colour levels)


def number(pkg, e, name, default=0):
    for t in ue2fmt.tags(pkg, e.data, e.flags):
        if t.name(pkg).lower() == name:
            r = Reader(e.data, t.value_at, t.end)
            return r.u8() if t.type == ue2fmt.BYTE else r.i32()
    return default


def rgb565(c):
    return ((c >> 11) & 31) * 255 // 31, ((c >> 5) & 63) * 255 // 63, (c & 31) * 255 // 31


def block_colours(data, at, fmt):
    """The 16 colours of the DXT block at data[at] (alpha left out)."""
    if fmt != DXT1:
        at += 8
    c0, c1, idx = struct.unpack_from('<HHI', data, at)
    p0, p1 = rgb565(c0), rgb565(c1)
    if c0 > c1 or fmt != DXT1:
        pal = [p0, p1, tuple((2 * a + b) // 3 for a, b in zip(p0, p1)), tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))]
    else:
        pal = [p0, p1, tuple((a + b) // 2 for a, b in zip(p0, p1)), (0, 0, 0)]
    return [pal[(idx >> (2 * k)) & 3] for k in range(16)]


class Image:
    """One DXT mip: its texels on demand and its blocks' mean colours."""

    def __init__(self, data, w, h, fmt):
        self.data, self.w, self.h, self.fmt = data, w, h, fmt
        self.bs = 8 if fmt == DXT1 else 16
        self.bw, self.bh = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
        self._blocks = {}

    def block(self, bx, by):
        k = (bx, by)
        if k not in self._blocks:
            self._blocks[k] = block_colours(self.data, (by * self.bw + bx) * self.bs, self.fmt)
        return self._blocks[k]

    def texel(self, x, y):
        x, y = int(x) % self.w, int(y) % self.h
        return self.block(x >> 2, y >> 2)[(y & 3) * 4 + (x & 3)]

    def means(self):
        out = []
        for by in range(self.bh):
            row = []
            for bx in range(self.bw):
                cs = self.block(bx, by)
                row.append(tuple(sum(c[k] for c in cs) / 16 for k in range(3)))
            out.append(row)
        return out


def chain_errors(mips, w, h, fmt):
    """[(mip, error)] of each DXT mip against the mip above it scaled down (see the header), where both have 2x2
    blocks or more."""
    out = []
    imgs = []
    for k, (pixels, _) in enumerate(mips):
        mw, mh = max(1, w >> k), max(1, h >> k)
        imgs.append(Image(pixels, mw, mh, fmt) if len(pixels) >= ((mw + 3) // 4) * ((mh + 3) // 4) *
                    (8 if fmt == DXT1 else 16) and pixels else None)
    for k in range(1, len(imgs)):
        a, b = imgs[k - 1], imgs[k]
        if a is None or b is None or b.bw < 2 or b.bh < 2 or a.bw != 2 * b.bw or a.bh != 2 * b.bh:
            continue
        ma, mb = a.means(), b.means()
        diff, vals = 0.0, []
        for y in range(b.bh):
            for x in range(b.bw):
                down = [sum(ma[2 * y + j][2 * x + i][c] for j in (0, 1) for i in (0, 1)) / 4 for c in range(3)]
                diff += sum(abs(p - q) for p, q in zip(down, mb[y][x])) / 3
                vals.append(sum(mb[y][x]) / 3)
        n = b.bw * b.bh
        mean = sum(vals) / n
        spread = (sum((v - mean) ** 2 for v in vals) / n) ** 0.5
        out.append((k, diff / n / (spread + 1.0)))
    return out


class Model:
    """The level's Model: points, vectors, nodes (vertex pool, surface, vertex count) and surfaces (material, base,
    texture axes)."""

    def __init__(self, pkg, i):
        e = pkg.exports[i]
        prof = pkg.profile
        r = Reader(e.data, ue2fmt.tags_end(pkg, e.data, e.flags))
        r.take(41)
        self.vectors = [struct.unpack('<3f', r.take(12)) for _ in range(r.index())]
        self.points = [struct.unpack('<3f', r.take(12)) for _ in range(r.index())]
        self.nodes = []
        for _ in range(r.index()):
            r.take(25)
            ix = [r.index() for _ in range(7)]
            r.take(19)
            nv = r.d[r.p - 1]
            r.take(20)
            self.nodes.append((ix[0], ix[1], nv))
        self.surfs = []
        for _ in range(r.index()):
            mat = prof.read_index(r)
            r.take(4)
            base, normal, u, v = (r.index() for _ in range(4))
            r.index()
            prof.read_index(r)
            r.take(20)
            self.surfs.append((mat, base, u, v))
        self.verts = []
        for _ in range(r.index()):
            self.verts.append(r.index())
            r.index()

    def polygons(self, mats):
        """[(material, [(position, (u, v) in texels)])] of the nodes whose surface's material is in mats."""
        out = []
        for pool, surf, nv in self.nodes:
            mat, base, u, v = self.surfs[surf]
            if mat not in mats:
                continue
            b, au, av = self.points[base], self.vectors[u], self.vectors[v]
            pts = []
            for k in range(nv):
                p = self.points[self.verts[pool + k]]
                d = [p[j] - b[j] for j in range(3)]
                pts.append((p, (sum(d[j] * au[j] for j in range(3)), sum(d[j] * av[j] for j in range(3)))))
            out.append((mat, pts))
        return out


def level_model(pkg):
    for i in range(len(pkg.exports)):
        if pkg.export_class(i) == 'Level' and pkg.exports[i].data:
            e = pkg.exports[i]
            ref = ue2lin.level_refs(pkg, e.data, e.flags)[1]
            if 0 < ref <= len(pkg.exports) and pkg.export_class(ref - 1) == 'Model':
                return Model(pkg, ref - 1)
    return None


def seam_samples(polys):
    """The shared edges of these polygons: [(material a, [uv along a's side]), (material b, [uv along b's side])],
    each side sampled half a texel inside its polygon."""
    def key(p):
        return tuple(round(c * 2) for c in p)
    edges = {}
    for n, (mat, pts) in enumerate(polys):
        cu = sum(t[0] for _, t in pts) / len(pts)
        cv = sum(t[1] for _, t in pts) / len(pts)
        for k in range(len(pts)):
            (pa, ta), (pb, tb) = pts[k], pts[(k + 1) % len(pts)]
            edges.setdefault(frozenset((key(pa), key(pb))), []).append((n, mat, key(pa), ta, tb, (cu, cv)))
    out = []
    steps = 48
    for sides in edges.values():
        if len(sides) != 2 or sides[0][0] == sides[1][0]:
            continue
        rows = []
        for n, mat, start, ta, tb, centre in sides:
            if start != sides[0][2]:
                ta, tb = tb, ta
            row = []
            for s in range(steps):
                f = (s + 0.5) / steps
                u, v = ta[0] + (tb[0] - ta[0]) * f, ta[1] + (tb[1] - ta[1]) * f
                du, dv = centre[0] - u, centre[1] - v
                d = max(1e-6, (du * du + dv * dv) ** 0.5)
                row.append((u + du / d, v + dv / d))
            rows.append((mat, row))
        out.append(rows)
    return out


def seam_error(samples, images, sizes):
    """The mean colour difference across the shared edges with each material drawn as images[material]."""
    total, n = 0.0, 0
    for (ma, ra), (mb, rb) in samples:
        ia, ib = images[ma], images[mb]
        for (ua, va), (ub, vb) in zip(ra, rb):
            ca = ia.texel(ua * ia.w / sizes[ma][0], va * ia.h / sizes[ma][1])
            cb = ib.texel(ub * ib.w / sizes[mb][0], vb * ib.h / sizes[mb][1])
            total += sum(abs(x - y) for x, y in zip(ca, cb)) / 3
            n += 1
    return total / n if n else 0.0


def streams(folders):
    out = {}
    for folder in folders:
        for p in sorted(glob.glob(os.path.join(folder, '**', '*.lin'), recursive=True)):
            try:
                s = xlin.Stream(p)
            except Exception:
                continue
            name = (s.url or os.path.splitext(os.path.basename(p))[0]).split('?')[0].lower()
            out.setdefault(name, p)
    return out


def check_map(path, lin, packages, types, out):
    name = os.path.splitext(os.path.basename(path))[0]
    stream = xlin.Stream(lin)
    d = stream.data
    pkg = uc2xpkg.Package.load(path)
    flags = 0
    texs = {}
    for i, e in enumerate(pkg.exports):
        if pkg.export_class(i) not in ue2lin.TEXTURES or not e.data:
            continue
        try:
            mips = uc1terrain.texture_mips(pkg, i)[1]
        except FormatError:
            continue
        if any(len(p) >= 64 for p, _ in mips):
            texs[i] = mips
    where = {}
    for i, mips in texs.items():
        where[i] = d.find(uc1precache.chain(mips))
        if where[i] < 0:
            out.append('%s: FLAG run %s: its mips are not one run of the stream' % (name, pkg.export_path(i)))
            flags += 1
        fmt = number(pkg, pkg.exports[i], 'format')
        if fmt in (DXT1, DXT3, DXT5):
            w, h = number(pkg, pkg.exports[i], 'usize'), number(pkg, pkg.exports[i], 'vsize')
            for k, err in chain_errors(mips, w, h, fmt):
                if err > CHAIN_LIMIT:
                    out.append('%s: FLAG chain %s: mip %d is not mip %d scaled down (%.2f)' % (
                        name, pkg.export_path(i), k, k - 1, err))
                    flags += 1
    # what the Xbox's order gives
    decided = {}
    terrain = set()
    for i in range(len(pkg.exports)):
        if pkg.export_class(i) == 'TerrainInfo' and pkg.exports[i].data and types is not None:
            try:
                t = uc1terrain.Terrain(pkg, i, types)
            except (FormatError, struct.error):
                continue
            refs = [t.terrainmap] + [r for pair in t.layers for r in pair] + [r for deco in t.decos for r in deco[:3]]
            terrain.update(r - 1 for r in refs if r > 0)
    if terrain and types is not None:
        got, _ = uc1terrain.place(pkg, d, packages, types)
        for i in got:
            if i in texs:
                out.append('%s: FLAG order %s: the terrain passes give it another run' % (name, pkg.export_path(i)))
                flags += 1
        decided.update({i: 'terrain passes' for i in terrain})
    start, _, used, why = uc1precache.section_pass(pkg, d, stream.end, packages, {})
    if used:
        got, _ = uc1precache.place(pkg, d, stream.end, packages)
        for i in got:
            out.append('%s: FLAG order %s: uc1precache.py gives it another run' % (name, pkg.export_path(i)))
            flags += 1
        decided.update({i: 'sections pass' if start is not None else 'sections pass (%s)' % why for i in used})
    # the groups of one length pattern
    groups = {}
    for i, mips in texs.items():
        groups.setdefault(tuple(len(p) for p, _ in mips), []).append(i)
    model = None
    for sig, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        how = sorted({decided.get(i, 'no order known') for i in group})
        out.append('%s: group %d x %s: %s; %s' % (
            name, len(group), list(sig), ', '.join('%s@%d' % (pkg.export_path(i), where[i])
                                                   for i in sorted(group, key=lambda i: where[i])), ', '.join(how)))
        fmt = number(pkg, pkg.exports[group[0]], 'format')
        if fmt not in (DXT1, DXT3, DXT5) or len(group) > 6:
            continue
        model = model or level_model(pkg)
        if model is None:
            continue
        refs = {i + 1: i for i in group}
        polys = model.polygons(set(refs))
        samples = seam_samples(polys)
        if not samples:
            continue
        top = next(k for k, n in enumerate(sig) if n)
        sizes, imgs = {}, {}
        for ref, i in refs.items():
            e = pkg.exports[i]
            w, h = number(pkg, e, 'usize'), number(pkg, e, 'vsize')
            sizes[ref] = (w, h)
            imgs[ref] = Image(texs[i][top][0], max(1, w >> top), max(1, h >> top), fmt)
        order = list(refs)
        now = seam_error(samples, imgs, sizes)
        best = min((seam_error(samples, dict(zip(order, perm)), sizes), perm)
                   for perm in itertools.permutations([imgs[r] for r in order]))
        line = '%s: seams of %s: %.1f across %d shared edges, %.1f with the best assignment' % (
            name, ', '.join(pkg.export_path(i) for i in group), now, len(samples), best[0])
        if now > SEAM_RATIO * best[0] and now - best[0] > SEAM_MIN:
            out.append('%s: FLAG seams %s' % (name, line.split(': ', 1)[1]))
            flags += 1
        else:
            out.append(line)
    return flags


def main(argv):
    args, maps = [], set()
    it = iter(argv[1:])
    for a in it:
        if a == '--map':
            maps.add(next(it, '').lower())
        else:
            args.append(a)
    if len(args) < 2:
        sys.exit(__doc__)
    root = args[0]
    lins = streams(args[1:])
    packages = uc1terrain.FolderPackages([root])
    types = uc1terrain.engine_types(packages)
    flags = 0
    for path in sorted(glob.glob(os.path.join(root, 'Maps', '*.ut2'))):
        name = os.path.splitext(os.path.basename(path))[0]
        if maps and name.lower() not in maps:
            continue
        lin = lins.get(name.lower())
        if lin is None:
            print('%s: no stream' % name)
            continue
        out = []
        flags += check_map(path, lin, packages, types, out)
        for line in out:
            print(line)
    print('%d placements flagged' % flags)
    sys.exit(1 if flags else 0)


if __name__ == '__main__':
    main(sys.argv)
