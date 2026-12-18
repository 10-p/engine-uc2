#!/usr/bin/env python3
"""uc1precache.py: the textures of an Unreal Championship map that its level's precache read, placed by the order the
Xbox read them in. Standard library only.

A texture's mips are lazy arrays the Xbox read after the level loaded, when it precached the level (TU 0x0010bdd0,
ULevel's precache): each actor's materials, then each section of the level's Model in index order, its material. A
texture's precache (TU 0x001bc100) reads its Detail's, then each of its mips not loaded yet, in order (an empty mip as
its count alone), then its animation's next frame's, a Cubemap's (TU 0x001bd200) then each face's: a texture's mips
are one run of the stream. A stream gives the
runs' bytes, not which texture each run is: textures of the map whose mips have the same lengths (the faces of a sky
box) are told apart by the order alone, and the cut and the replays pick among them by guesswork.

  sections  the sections' materials end the level's precache, so the stream ends with them: the pass is walked
            from the earliest start from which the sections' textures, in section order, account for every array up
            to the stream's end (the shipped textures by their bytes, the map's by their lengths; a texture already
            loaded is not read again, uc1terrain.Passes). The textures of the map one mip-length pattern gives are
            placed when the pass reads every one of them the sections use.
  runs      a texture of the map whose mips are not one run of the stream (the cut or a replay gave it arrays of
            several runs, or of a run the sections pass placed) takes the one run of its mips' lengths that no other
            texture of the map holds and that is not a shipped package's.

    import uc1precache
    got, lines = uc1precache.place(pkg, stream_bytes, end, packages, gaps)
        pkg       the map (uc2xpkg.Package, each export's data as cut)
        end       where the stream's recording ends (xlin.Stream.end)
        packages  uc1terrain.FolderPackages: the textures the map imports; its paths are the shipped packages whose
                  bytes a run must not be
        gaps      {export: [(mip, bytes the stream skipped)]} of the map's textures whose mips the cut left empty
        got       {texture export: [(pixels, the 10 bytes of sizes)] per mip}, the textures whose mips change
        lines     the report, one line per pass and per texture that changes

  tools/uc1precache.py check <game folder> <stream.lin>            what the passes give, against the map's textures
  tools/uc1precache.py fix <game folder> <stream.lin> <out.ut2>    the map with those textures placed
(the map is <game folder>/Maps/<the stream's map>.ut2; its imports are looked for in the game folder, the shipped
packages a run must not be are those outside Maps/.)
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ue2fmt      # noqa: E402
import ue2lin      # noqa: E402
import uc1terrain  # noqa: E402
import uc2xpkg     # noqa: E402
import xlin        # noqa: E402
from ue2fmt import FormatError, Reader, pack_index  # noqa: E402


def section_materials(pkg):
    """The material reference of each section of the level's Model, in index order, or None. The Model's data after
    its Polys reference (ue2lin.model_polys_ref): Bounds, LeafHulls, Leaves, Lights, RootOutside, Linked, then the
    Sections (FBspSection: vertices of 40 bytes, revision, material, node count, flags, light map)."""
    level = next((i for i in range(len(pkg.exports)) if pkg.export_class(i) == 'Level' and pkg.exports[i].data), None)
    if level is None:
        return None
    e = pkg.exports[level]
    try:
        ref = ue2lin.level_refs(pkg, e.data, e.flags)[1]
        if not 0 < ref <= len(pkg.exports) or pkg.export_class(ref - 1) != 'Model' or not pkg.exports[ref - 1].data:
            return None
        m = pkg.exports[ref - 1]
        prof = pkg.profile
        at, _ = ue2lin.model_polys_ref(m.data, ue2fmt.tags_end(pkg, m.data, m.flags), len(m.data), prof)
        r = Reader(m.data, at)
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
        out = []
        for _ in range(r.index()):
            r.take(40 * r.index())
            r.i32()
            out.append(prof.read_index(r))
            r.take(12)
        return out
    except (FormatError, struct.error):
        return None


def chain(mips):
    """The bytes a texture's precache reads for these mips: each mip's count, then its bytes."""
    return b''.join(pack_index(len(pixels)) + pixels for pixels, _ in mips)


class Runs:
    """The runs of a map's textures in its stream: where each texture's mips are read one after the other."""

    def __init__(self, pkg, d, packages):
        self.pkg, self.d, self.packages = pkg, d, packages
        self._files = None

    def signature(self, mips):
        return tuple(len(pixels) for pixels, _ in mips)

    def at(self, p, lengths):
        """Where the arrays of these lengths read from p end, or None."""
        for n in lengths:
            try:
                r = Reader(self.d, p)
                if r.index() != n:
                    return None
            except FormatError:
                return None
            p = r.p + n
            if p > len(self.d):
                return None
        return p

    def find(self, lengths, lo=0, hi=None):
        """Every place in [lo, hi) where arrays of these lengths are read one after the other: [(start, end)]."""
        hi = len(self.d) if hi is None else hi
        lead = next((k for k, n in enumerate(lengths) if n), None)
        if lead is None:
            return []
        key = pack_index(lengths[lead])
        out = []
        at = self.d.find(key, lo + lead)
        while 0 <= at < hi:
            s = at - lead
            e = self.at(s, lengths)
            if e is not None and e <= hi:
                out.append((s, e))
            at = self.d.find(key, at + 1)
        return out

    def places(self, s, lengths):
        """The (start, length) of each array read from s."""
        out = []
        for n in lengths:
            r = Reader(self.d, s)
            r.index()
            out.append((r.p, n))
            s = r.p + n
        return out

    def shipped(self, pixels):
        """Whether these bytes are in a shipped package's file (the packages' paths, not the maps)."""
        if self._files is None:
            self._files = [p for name, p in sorted(self.packages.paths.items())
                           if os.path.basename(os.path.dirname(p)).lower() != 'maps']
        for p in self._files:
            with open(p, 'rb') as f:
                if f.read().find(pixels) >= 0:
                    return True
        return False


def section_pass(pkg, d, end, packages, gaps):
    """The sections pass: (start, {map texture export: [(at, n)] per mip}, [map textures the sections use], why),
    start None and why telling why when there is none."""
    mats = section_materials(pkg)
    if mats is None:
        return None, {}, [], 'the level\'s Model is not read'
    passes = uc1terrain.Passes(pkg, d, packages, gaps)
    seq, unknown = [], []
    for ref in mats:
        if not ref:
            continue
        units = passes.material_units(ref)
        if units is None:
            unknown.append(pkg.ref_path(ref))
        else:
            seq += units
    used = []
    for u in seq:
        if u.export is not None and u.export not in used:
            used.append(u.export)
    for ref in mats:
        if 0 < ref <= len(pkg.exports) and uc1terrain.is_texture(pkg, ref - 1) and ref - 1 not in used:
            used.append(ref - 1)
    if unknown:
        return None, {}, used, 'a section\'s material is not known here (%s)' % ', '.join(unknown)
    starts = set()
    for u in seq:
        lead = next((k for k, w in enumerate(u.items) if w), None)
        if lead is None:
            continue
        first = u.items[lead]
        key = pack_index(first) if isinstance(first, int) else pack_index(len(first)) + first[:64]
        at = d.find(key)
        while 0 <= at < end:
            if at - lead >= 0:
                starts.add(at - lead)
            at = d.find(key, at + 1)
    for s in sorted(starts):
        if not passes.chain_reaches(s, end):
            continue
        p = s
        loaded = set()
        got = {}
        for u in seq:
            if u.key in loaded:
                continue
            loaded.add(u.key)
            e = passes.matches(u, p)
            if e is None:
                continue        # loaded before the pass: not read again
            if u.export is not None:
                got[u.export] = passes.places(u, p)
            p = e
        if p == end:
            return s, got, used, ''
    return None, {}, used, 'no start from which the sections\' textures account for the stream\'s end'


def place(pkg, d, end, packages, gaps=None):
    """The textures of map pkg from its stream's bytes d (see the module's header): (got, lines)."""
    gaps = gaps or {}
    runs = Runs(pkg, d, packages)
    lines = []
    current = {}            # texture export -> [(pixels, sizes)], as cut and as placed here
    for i in range(len(pkg.exports)):
        if uc1terrain.is_texture(pkg, i) and pkg.exports[i].data:
            try:
                current[i] = uc1terrain.texture_mips(pkg, i)[1]
            except FormatError:
                pass
    got = {}

    def lengths(i):
        skipped = dict(gaps.get(i, ()))
        return tuple(uc1terrain.count_of(skipped[k]) if not pixels and k in skipped else len(pixels)
                     for k, (pixels, _) in enumerate(current[i]))

    def put(i, at):
        new = [(d[a:a + n], sizes) for (a, n), (_, sizes) in zip(at, current[i])]
        if new != current[i]:
            got[i] = current[i] = new

    owned = {}              # map texture export -> (start, end) of the run it holds
    start, at, used, why = section_pass(pkg, d, end, packages, gaps)
    if start is None and used:
        lines.append('sections pass: %s' % why)
    elif used:
        by_sig = {}
        for i in used:
            by_sig.setdefault(lengths(i), []).append(i)
        confirmed, placed, left = [], [], []
        for sig, group in sorted(by_sig.items()):
            if any(i not in at for i in group):
                left += group
                continue
            for i in group:
                before = current[i]
                put(i, at[i])
                owned[i] = (at[i][0][0] - len(pack_index(at[i][0][1])), at[i][-1][0] + at[i][-1][1])
                (placed if current[i] != before else confirmed).append(i)
        lines.append('sections pass %d-%d: %d textures of the map confirmed, %d placed%s%s' % (
            start, end, len(confirmed), len(placed), ' (%s)' % ', '.join(pkg.export_path(i) for i in placed)
            if placed else '', '; left as they were, the pass not reading every texture of their mips\' lengths: %s' %
            ', '.join(pkg.export_path(i) for i in left) if left else ''))
    # every other texture of the map: one run that no placed texture holds, or the one free run of its lengths
    placed_runs = list(owned.values())
    for i, mips in sorted(current.items()):
        if i in owned or not any(len(p) >= 64 for p, _ in mips):
            continue
        s = d.find(chain(mips))
        if s >= 0 and not any(a < s + len(chain(mips)) and s < b for a, b in placed_runs):
            owned[i] = (s, s + len(chain(mips)))
    for i, mips in sorted(current.items()):
        if i in owned or not any(len(p) >= 64 for p, _ in mips):
            continue
        sig = lengths(i)
        free = [(s, e) for s, e in runs.find(sig, 0, end)
                if not any(a < e and s < b for a, b in owned.values())]
        free = [(s, e) for s, e in free
                if not runs.shipped(max((d[a:a + n] for a, n in runs.places(s, sig)), key=len))]
        if len(free) != 1:
            lines.append('%s: its mips are not one run of the stream, and %d runs of their lengths are free' % (
                pkg.export_path(i), len(free)))
            continue
        s, e = free[0]
        put(i, runs.places(s, sig))
        owned[i] = (s, e)
        lines.append('%s: its mips were not one run of the stream; it takes the one free run of their lengths '
                     '(%d-%d)' % (pkg.export_path(i), s, e))
    return got, lines


def main(argv):
    if len(argv) < 4 or argv[1] not in ('check', 'fix') or (argv[1] == 'fix') != (len(argv) == 5):
        sys.exit(__doc__)
    root, lin = argv[2], argv[3]
    stream = xlin.Stream(lin)
    name = os.path.splitext(os.path.basename(stream.url.split('?')[0] if stream.url else lin))[0]
    path = uc2xpkg.find_ci(root, 'Maps/%s.ut2' % name)
    if not path or not os.path.isfile(path):
        sys.exit('%s: no Maps/%s.ut2' % (root, name))
    pkg = uc2xpkg.Package.load(path)
    got, lines = place(pkg, stream.data, stream.end, uc1terrain.FolderPackages([root]))
    if lines:
        print('\n'.join('%s: %s' % (name, line) for line in lines))
    if argv[1] == 'fix' and not got:
        print('%s: nothing changes, %s not written' % (name, argv[4]))
    elif argv[1] == 'fix':
        with open(path, 'rb') as f:
            data = bytearray(f.read())
        for i, mips in got.items():
            e = pkg.exports[i]
            head, old = uc1terrain.texture_mips(pkg, i)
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
