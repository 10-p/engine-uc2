#!/usr/bin/env python3
"""cook-lin-packages.py: rebuild the packages a disc holds only in its linear-load streams (.lin), in their own format,
merged across streams. Standard library only.

Input (read only):
  --in <dir>        a disc folder (System/*.lin) or an add-on folder (*.lin below it); repeatable
  --known <dir>     packages already on the disc, by their archive paths (an expanded module archive); repeatable
  --known-file <f>  one more such package (an add-on's loose package); repeatable
  --replay <dir>    an engine replay of one stream: the packages the engine wrote as it loaded the stream (each byte at
                    its file offset) and reads.txt (phase, stream position, archive path, file offset, length per
                    read); what it read whole (an object, or a texture's mips) replaces or fills the cut; repeatable

Output (--out <game folder>):
  Maps/<Map>.ut2, StaticMeshes/<Pkg>.usx    every package a stream holds that is not a known one, named by the stream's
                                             archive directory, written in its own format (ue2fmt.py profile)
  Maps/xbox-packages.txt                     per stream and per package what was found, merged and left out
  Held/Maps/<Map>.ut2                        a map held back: an export the Xbox loaded with it (one of the map's
                                             exports with a load flag, or one its loader queued from another package)
                                             was not placed, a texture its terrains read holds no pixels, or a
                                             mip the stream skipped and its replay read (or, without a replay, any
                                             such mip) was not found; the report lists them. The game does not see
                                             this folder.

Each stream is cut by tools/ue2lin.py (one worker per stream, --jobs at a time; each start and end is a progress line,
cookprogress.py). The terrains' textures are placed last, from the order of the Xbox passes that read them
(tools/uc1terrain.py), over what the cut and the replays gave them, then the textures of the level's sections by the
order of the sections and each texture not given one run of the stream (tools/uc1precache.py). A package several
streams hold (a static mesh package several maps use) is merged: the tables must
be the same in every stream, and an export two streams hold must be the same bytes. Exports no stream holds (the
editor's, and those no map loaded) are written without data and flagged for no load context, so the engine never
creates them; arrays the loader skipped (a static mesh's RawTriangles, a texture's mips below its LOD) are written
empty. tools/cook.py runs it as one step of an archive disc's cook.

  tools/cook-lin-packages.py --in <disc> [--in <add-on>] --known <expanded archive> --out <game folder> [--jobs N]
                             [--only DM-Antalus,MenuLevel] [--replay <dir>]...
"""

import argparse
import bisect
import concurrent.futures
import os
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cookprogress  # noqa: E402
import ue2fmt        # noqa: E402
import ue2lin        # noqa: E402
import uc1precache   # noqa: E402
import uc1terrain    # noqa: E402
import uc2xpkg       # noqa: E402
import xlin          # noqa: E402

_state = {}
HELD = 'Held'           # the folder of the maps not shipped, below --out


def _init(known_dirs, known_files):
    known = ue2lin.Known()
    for root in known_dirs:
        for dirpath, _, files in os.walk(root):
            for fn in sorted(files):
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, root).replace(os.sep, '\\')
                with open(path, 'rb') as f:
                    known.add(rel, f.read())
    for path in known_files:
        with open(path, 'rb') as f:
            known.add(os.path.basename(path), f.read())
    _state['known'] = known


def terrain_maps(pkg, i, data, types):
    """The textures a TerrainInfo reads when the terrain is set up: its TerrainMap (the heightmap), each layer's
    AlphaMap and each decoration layer's DensityMap, ScaleMap and ColorMap; the layers' materials are only drawn.
    References, in tag order."""
    prof = pkg.profile
    out = []
    try:
        r = ue2fmt.Reader(data)
        prof.skip_frame(r, pkg.exports[i].flags)
        for t in ue2fmt.tags(pkg, data, pkg.exports[i].flags):
            name = t.name(pkg).lower()
            v = ue2fmt.Reader(data, t.value_at, t.end)
            if name == 'terrainmap' and t.type == ue2fmt.OBJECT:
                out.append(prof.read_index(v))
            elif name == 'layers' and t.type == ue2fmt.STRUCT:
                f = types.field('terraininfo', 'layers')
                out += [ref for _, ref in types.named_refs(f[3], v, prof, ('alphamap',))]
            elif name == 'decolayers' and t.type == ue2fmt.ARRAY:
                f = types.field('terraininfo', 'decolayers')
                for _ in range(v.index()):
                    out += [ref for _, ref in types.named_refs(f[4][3], v, prof,
                                                               ('densitymap', 'scalemap', 'colormap'))]
    except (ue2fmt.FormatError, TypeError, IndexError):
        pass
    return out


def tables(pkg):
    """A package's tables, for comparing two streams' headers."""
    return (pkg.version, pkg.licensee, pkg.flags, pkg.guid, tuple(pkg.names), tuple(pkg.imports),
            tuple((e.cls, e.sup, e.pkg, e.name, e.flags, e.size, e.offset) for e in pkg.exports),
            tuple(tuple(g) for g in pkg.gens or ()))


def _job(args):
    number, total, path = args
    cookprogress.line('processing stream %d of %d: %s' % (number, total, path))
    t = time.time()
    try:
        res = ue2lin.read_stream(path, _state['known'])
    except Exception as ex:    # one bad stream must not lose the others: reported
        return path, None, '%s: %s' % (type(ex).__name__, ex), time.time() - t
    rp = res.replay
    how = {'front': 0, 'later in the queue': 0, 'passed by the queue': 0, 'by their data': 0,
           'queued and found in unexplained bytes': 0}
    for step in rp.trace:
        how['front' if step[3] == 0 else 'later in the queue' if isinstance(step[3], int) else
            'passed by the queue' if step[3] == 'passed' else
            'queued and found in unexplained bytes' if step[3] == 'found later' else 'by their data'] += 1
    pkgs = {sp.name: sp.pkg for sp in rp.packages}
    missing = {}
    for name, i in rp.missing:
        key = '%s %s' % (name.replace('\\', '/').rsplit('/', 1)[-1], pkgs[name].export_class(i))
        missing[key] = missing.get(key, 0) + 1
    terrain = set()
    if rp.packages:
        sp = rp.packages[0]
        for i, c in sp.cuts.items():
            if sp.pkg.export_class(i) == 'TerrainInfo':
                terrain |= {ref - 1 for ref in terrain_maps(sp.pkg, i, c.data, _state['known'].types)
                            if 0 < ref <= len(sp.pkg.exports) and sp.pkg.export_class(ref - 1) in ue2lin.TEXTURES}
    out = {'url': res.stream.url, 'recorded': res.stream.end - res.stream.start, 'known': rp.matcher.bytes,
           'unexplained': sum(b - a for a, b in rp.unexplained), 'how': how, 'settled': rp.settled,
           'missing': missing, 'mips': (rp.lazy_found, rp.lazy_missing), 'alone': rp.alone,
           'specs': rp.specs_found, 'map': rp.packages[0].name if rp.packages else None,
           'queued': sorted(set(rp.missing)), 'terrain': sorted(terrain), 'packages': {}}
    for name, sp in res.packages.items():
        cuts = {i: (c.data, list(c.lazy), c.skipped, list(c.gaps)) for i, c in sp.cuts.items()}
        out['packages'][name] = {'tables': tables(sp.pkg), 'cuts': cuts}
    return path, out, None, time.time() - t


def streams(inputs):
    found = []
    for root in inputs:
        for dirpath, _, files in os.walk(root):
            for fn in sorted(files):
                if fn.lower().endswith('.lin'):
                    found.append(os.path.join(dirpath, fn))
    return sorted(found, key=lambda p: -os.path.getsize(p))


def build(name, tabs, cuts):
    """The package of these tables with the merged exports' data."""
    pkg = uc2xpkg.Package()
    pkg.version, pkg.licensee, pkg.flags, pkg.guid, names, imports, exports, gens = tabs
    pkg.names, pkg.imports = list(names), list(imports)
    pkg.gens = [tuple(g) for g in gens] or None
    for i, (cls, sup, outer, nm, flags, size, offset) in enumerate(exports):
        e = uc2xpkg.Export(cls, sup, outer, nm, flags, size, offset)
        got = cuts.get(i)
        if got is None:
            e.data, e.lazy = b'', ()
            e.flags &= ~(uc2xpkg.RF_LoadRuntime | uc2xpkg.RF_LoadForEdit)
        else:
            e.data, e.lazy = got[0], tuple(got[1])
        pkg.exports.append(e)
    return pkg


def merge_mips(pkg, i, a, b):
    """One texture cut from two streams that drew different mips of it: the mips either has (the ones both have
    must be the same bytes), or None when they are not two views of one texture."""
    e = pkg.exports[i]
    if pkg.export_class(i) not in ue2lin.TEXTURES:
        return None
    try:
        head = ue2fmt.tags_end(pkg, a[0], e.flags)
        if a[0][:head] != b[0][:head]:
            return None
        ma, mb = ue2lin.texture_mips(a[0], head), ue2lin.texture_mips(b[0], head)
    except ue2fmt.FormatError:
        return None
    if len(ma) != len(mb):
        return None
    mips = []
    for (pa, sa), (pb, sb) in zip(ma, mb):
        if sa != sb or pa and pb and pa != pb:
            return None
        mips.append((pa or pb, sa))
    data, lazy = ue2lin.texture_data(a[0], head, mips)
    gaps = [(k, gap) for k, gap in a[3] if not mips[k][0]]
    return data, lazy, sum(gap for _, gap in gaps), gaps


def settle(name, m, i, versions):
    """One export's data from the streams that cut it: texture cuts that are views of one texture merge their
    mips; otherwise the data most streams cut (the first stream's on a tie) wins and the others are reported."""
    groups = []         # [cut, streams]
    for cut, stream in versions:
        for g in groups:
            if g[0][0] == cut[0]:
                g[1].append(stream)
                break
            if 'pkg' not in m:
                m['pkg'] = build(name, m['tables'], {})
            both = merge_mips(m['pkg'], i, g[0], cut)
            if both is not None:
                g[0] = both
                g[1].append(stream)
                break
        else:
            groups.append([cut, [stream]])
    best = max(groups, key=lambda g: len(g[1]))
    for g in groups:
        if g is not best:
            m['conflicts'].append('export %d: %s cut other data than %s (kept)' % (
                i, ', '.join(g[1]), ', '.join(best[1])))
    return best[0]


def path_check(pkg):
    """(ReachSpecs whose Start is the NavigationPoint whose PathList holds them, ReachSpecs in PathLists): how far
    the cut assigned a level's ReachSpecs to the right exports."""
    prof = pkg.profile
    owner = {}
    for i, e in enumerate(pkg.exports):
        if not e.data:
            continue
        try:
            for t in ue2fmt.tags(pkg, e.data, e.flags):
                if t.type == ue2fmt.ARRAY and t.name(pkg) == 'PathList':
                    r = ue2fmt.Reader(e.data, t.value_at, t.end)
                    for _ in range(r.index()):
                        owner[prof.read_index(r) - 1] = i
        except ue2fmt.FormatError:
            pass
    good = 0
    for j, i in owner.items():
        e = pkg.exports[j] if 0 <= j < len(pkg.exports) else None
        if e is None or not e.data:
            continue
        try:
            for t in ue2fmt.tags(pkg, e.data, e.flags):
                if t.name(pkg) == 'Start' and prof.read_index(ue2fmt.Reader(e.data, t.value_at, t.end)) == i + 1:
                    good += 1
        except ue2fmt.FormatError:
            pass
    return good, len(owner)


def replay_reads(d):
    """{member (lower case, '\\'): sorted merged [(start, end)]} of the file ranges an engine replay read
    (reads.txt: phase, stream position, member, offset, length)."""
    got = {}
    with open(os.path.join(d, 'reads.txt')) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 5:
                got.setdefault(parts[2].lower(), []).append((int(parts[3]), int(parts[3]) + int(parts[4])))
    out = {}
    for member, spans in got.items():
        merged = []
        for a, b in sorted(spans):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        out[member] = merged
    return out


def covered(spans, a, b):
    """Whether the sorted merged spans cover [a, b)."""
    k = bisect.bisect_right(spans, (a, float('inf'))) - 1
    return b <= a or k >= 0 and spans[k][0] <= a and spans[k][1] >= b


def find_file(root, member):
    cur = root
    for part in member.split('\\'):
        if not os.path.isdir(cur):
            return None
        hit = [e for e in os.listdir(cur) if e.lower() == part.lower()]
        if not hit:
            return None
        cur = os.path.join(cur, hit[0])
    return cur if os.path.isfile(cur) else None


def replay_cut(pkg, i, raw, spans):
    """Export i's data from an engine replay's file bytes raw and the ranges it read: (data, lazy, skipped, gaps)
    as a cut gives them, or None. An export read whole is taken as it is (its SeekPos made relative); a static
    mesh read whole but for its RawTriangles gets them empty; a texture whose mips were not all read keeps the
    ones read and writes the others empty."""
    e = pkg.exports[i]
    a, b = e.offset, e.offset + e.size
    if covered(spans, a, b):
        data, lazy = ue2lin.lazy_bytes(raw[a:b], a)
        return data, lazy, 0, []
    if pkg.export_class(i) == 'StaticMesh':
        # read whole but for RawTriangles, which the loader skips: written empty, as the cut writes it
        try:
            data = raw[a:b]
            head = ue2fmt.tags_end(pkg, data, e.flags)
            k, _ = ue2lin.staticmesh_layout(data, head, len(data), pkg.profile)
            v = struct.unpack_from('<i', data, k)[0] - a
            if not k + 4 <= v <= len(data) or not covered(spans, a, a + k + 4) or not covered(spans, a + v, b):
                return None
            return data[:k] + struct.pack('<i', k + 5) + b'\0' + data[v:], [k], v - (k + 4), []
        except (ue2fmt.FormatError, struct.error):
            return None
    if pkg.export_class(i) not in ue2lin.TEXTURES:
        return None
    try:
        data = raw[a:b]
        head = ue2fmt.tags_end(pkg, data, e.flags)
        if not covered(spans, a, a + head):
            return None
        r = ue2fmt.Reader(data, head)
        count = r.index()
        if not covered(spans, a + head, a + r.p):
            return None
        mips, gaps, skipped = [], [], 0
        for k in range(count):
            at = r.p
            if not covered(spans, a + at, a + at + 4):
                return None
            end = r.i32() - a
            if not r.p <= end <= len(data) - 10 or not covered(spans, a + end, a + end + 10):
                return None
            if covered(spans, a + r.p, a + end):
                rr = ue2fmt.Reader(data, r.p)
                n = rr.index()
                if rr.p + n != end:
                    return None
                pixels = data[rr.p:end]
            else:
                pixels = b''
                gaps.append((k, end - r.p))
                skipped += end - r.p
            r = ue2fmt.Reader(data, end)
            mips.append((pixels, r.take(10)))
        if r.p != len(data):
            return None
        out, lazy = ue2lin.texture_data(data, head, mips)
        return out, lazy, skipped, gaps
    except (ue2fmt.FormatError, struct.error):
        return None


def apply_replay(d, merged):
    """Puts what an engine replay of a stream read into the rebuilt packages it holds: an export the replay read
    (whole, or a texture's header with some of its mips) replaces the cut's. Report lines."""
    reads = replay_reads(d)
    lines = []
    for name in sorted(merged):
        m = merged[name]
        spans = reads.get(name.lower())
        path = find_file(d, name) if spans else None
        if path is None:
            continue
        raw = open(path, 'rb').read()
        pkg = build(name, m['tables'], {})
        counts = {'equal': 0, 'corrected': 0, 'added': 0, 'mips added': 0}
        corrected = []
        # what the replay read anything of: the objects the Xbox loaded from this package
        m['replayed'] = True
        read = m.setdefault('read', set())
        starts = [x for x, _ in spans]
        for i, e in enumerate(pkg.exports):
            k = bisect.bisect_left(starts, e.offset + e.size)
            if e.size and k and spans[k - 1][1] > e.offset:
                read.add(i)
        for i, e in enumerate(pkg.exports):
            # the table's flags: build() clears the load flags of what has no data yet
            if not e.size or not m['tables'][6][i][4] & uc2xpkg.RF_LoadRuntime or e.offset + e.size > len(raw):
                continue
            got = replay_cut(pkg, i, raw, spans)
            if got is None:
                continue
            if pkg.export_class(i) in ue2lin.TEXTURES:
                # the mips no replay read: several replays of one package narrow them down
                unread = {k for k, _ in got[3]}
                had = m.setdefault('unread', {}).get(i)
                m['unread'][i] = unread if had is None else had & unread
            old = m['cuts'].get(i)
            if old is not None and old[0] == got[0]:
                counts['equal'] += 1
                continue
            if old is not None and got[3] and len(got[3]) >= len(old[3]):
                # the cut found as many of this texture's mips as the replay read, or more: the cut's stays
                continue
            if old is None:
                counts['added'] += 1
            elif old[3] and len(got[3]) < len(old[3]):
                counts['mips added'] += 1
            else:
                counts['corrected'] += 1
                corrected.append('%s %s' % (pkg.export_class(i), pkg.export_path(i)))
            m['cuts'][i] = got
        lines.append('replay %s: %s: %s' % (os.path.basename(os.path.normpath(d)), name.replace('\\', '/'),
                                             ', '.join('%d %s' % (v, k) for k, v in counts.items())))
        if corrected:
            lines.append('    the cut differs from the replay: %s' % ', '.join(corrected))
    return lines


def place_terrain(path, name, merged, packages, types):
    """A map's terrain textures where the passes of the Xbox that read them put them in its stream (uc1terrain.py),
    over what the cut and the replays gave them, and the textures the cut gave their arrays. Report lines."""
    m = merged[name]
    pkg = build(name, m['tables'], m['cuts'])
    gaps = {i: c[3] for i, c in m['cuts'].items() if c[3]}
    got, lines = uc1terrain.place(pkg, xlin.Stream(path).data, packages, types, gaps)
    for i, mips in got.items():
        data, _, _, old = m['cuts'][i]
        head = ue2fmt.tags_end(pkg, data, m['tables'][6][i][4])
        data, lazy = ue2lin.texture_data(data, head, mips)
        left = [(k, gap) for k, gap in old if not mips[k][0]]
        m['cuts'][i] = (data, lazy, sum(gap for _, gap in left), left)
    return ['%s: %s' % (os.path.basename(path), line) for line in lines]


def place_precache(path, name, merged, packages):
    """A map's textures where its level's precache put them in its stream (uc1precache.py): the sections' textures by
    the order of the sections, and each texture the cut or the replays gave arrays of several runs, its one free
    run. Report lines."""
    m = merged[name]
    pkg = build(name, m['tables'], m['cuts'])
    gaps = {i: c[3] for i, c in m['cuts'].items() if c[3]}
    stream = xlin.Stream(path)
    got, lines = uc1precache.place(pkg, stream.data, stream.end, packages, gaps)
    for i, mips in got.items():
        data, _, _, old = m['cuts'][i]
        head = ue2fmt.tags_end(pkg, data, m['tables'][6][i][4])
        data, lazy = ue2lin.texture_data(data, head, mips)
        left = [(k, gap) for k, gap in old if not mips[k][0]]
        m['cuts'][i] = (data, lazy, sum(gap for _, gap in left), left)
    return ['%s: %s' % (os.path.basename(path), line) for line in lines]


def texture_pixels(name, m, i):
    """Whether texture i of a merged package has data in at least one of its mips."""
    data = m['cuts'][i][0]
    pkg = build(name, m['tables'], {})
    try:
        head = ue2fmt.tags_end(pkg, data, m['tables'][6][i][4])
        return any(pixels for pixels, _ in ue2lin.texture_mips(data, head))
    except ue2fmt.FormatError:
        return False


def holes(results, merged):
    """The maps not to ship: {map package: [(package, export, why)]}. Every export of a map with a load flag (all
    but the editor's brushes, models and polys; with a replay of the map, those it read) was loaded by the Xbox
    when it loaded the map, and so was every export of another package the loader queued for it: each must be
    placed (why ''). A texture a terrain reads
    (its heightmap, alpha, density and scale maps) must hold pixels ('terrain'). A texture mip the stream skipped
    at load and the cut did not find later must be one an engine replay of the stream never read ('mips'): the
    Xbox read the others when it drew the texture."""
    held = {}
    for out in results.values():
        mp = out['map']
        if mp not in merged:
            continue
        m = merged[mp]
        # with a replay, what it read of the map is what the Xbox loaded
        got = {(mp, i, '') for i, e in enumerate(m['tables'][6]) if e[4] & uc2xpkg.RF_LoadRuntime and e[5] and
               i not in m['cuts'] and (not m.get('replayed') or i in m['read'])}
        got |= {(n, i, '') for n, i in out['queued'] if n in merged and i not in merged[n]['cuts']}
        got |= {(mp, i, 'terrain') for i in out['terrain'] if i in m['cuts'] and not texture_pixels(mp, m, i)}
        for n, cut in out['packages'].items():
            final = merged.get(n, {}).get('cuts', {})
            for i, c in cut['cuts'].items():
                if c[3] and i in final:
                    unread = merged[n].get('unread', {}).get(i)
                    if any(unread is None or k not in unread for k, _ in final[i][3]):
                        got.add((n, i, 'mips'))
        if got:
            held[mp] = sorted(got)
    for name in {n for v in held.values() for n, _, _ in v}:
        merged[name]['pkg'] = build(name, merged[name]['tables'], {})
    return held


def check_lazy(path, lazies):
    """The written package's lazy arrays: each SeekPos must be the file offset where its array ends (a compact count
    and that many bytes; an empty RawTriangles is the count 0 alone). Returns the exports whose arrays do not."""
    pkg = uc2xpkg.Package.load(path)
    with open(path, 'rb') as f:
        data = f.read()
    bad = []
    for i, fields in lazies.items():
        e = pkg.exports[i]
        for at in fields:
            pos = e.offset + at
            v = struct.unpack_from('<i', data, pos)[0]
            r = ue2fmt.Reader(data, pos + 4)
            n = r.index()
            if r.p + n != v and not (n == 0 and v == r.p):
                bad.append(i)
                break
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--in', dest='inputs', action='append', required=True)
    ap.add_argument('--known', action='append', default=[])
    ap.add_argument('--known-file', action='append', default=[])
    ap.add_argument('--out', required=True)
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument('--only', default='', help='comma list of stream names (without .lin)')
    ap.add_argument('--replay', action='append', default=[],
                    help='an engine replay of a stream: its packages and reads.txt (repeatable)')
    a = ap.parse_args()
    only = {x.strip().lower() for x in a.only.split(',') if x.strip()}
    todo = [p for p in streams(a.inputs) if not only or os.path.splitext(os.path.basename(p))[0].lower() in only]
    if not todo:
        sys.exit('no linear-load streams under %s' % ', '.join(a.inputs))
    items = cookprogress.Count('stream', len(todo))
    results = {}
    failed = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=a.jobs, initializer=_init,
                                                initargs=(a.known, a.known_file)) as pool:
        futs = {pool.submit(_job, (k + 1, len(todo), p)): p for k, p in enumerate(todo)}
        for fut in concurrent.futures.as_completed(futs):
            path, out, err, secs = fut.result()
            if err:
                failed.append((path, err))
                items.end(os.path.basename(path), secs, 'FAILED: %s' % err)
                continue
            results[path] = out
            items.end(os.path.basename(path), secs, '%d packages' % len(out['packages']))
    items.done()

    # merge, in stream name order so that the report does not depend on which worker finished first
    merged = {}
    report = []
    for path in sorted(results, key=lambda p: os.path.basename(p).lower()):
        out = results[path]
        line = ('%s: url %s, %d bytes recorded, %d of known packages matched, %d not explained; exports found %s; '
                '%d ReachSpecs given to the PathList their Start names (%d found next to their PathList\'s others); '
                '%d texture mips read later found, %d not; %d objects whose data is the None tag alone (groups)' % (
                    os.path.basename(path), out['url'], out['recorded'], out['known'], out['unexplained'],
                    ', '.join('%d %s' % (v, k) for k, v in out['how'].items()), out['settled'], out['specs'],
                    *out['mips'], out['alone']))
        report.append(line)
        if out['missing']:
            report.append('    queued by the loader and not found: %s' % ', '.join(
                '%d %s' % (v, k) for k, v in sorted(out['missing'].items())))
        for name, got in sorted(out['packages'].items()):
            m = merged.setdefault(name, {'tables': got['tables'], 'cuts': {}, 'streams': [], 'conflicts': [],
                                         'versions': {}})
            m['streams'].append(os.path.basename(path))
            if got['tables'] != m['tables']:
                m['conflicts'].append('%s: tables differ' % os.path.basename(path))
                continue
            for i, cut in got['cuts'].items():
                m['versions'].setdefault(i, []).append((cut, os.path.basename(path)))
            report.append('    %s: %d exports' % (name, len(got['cuts'])))
    for name in sorted(merged):
        m = merged[name]
        for i, versions in sorted(m['versions'].items()):
            m['cuts'][i] = settle(name, m, i, versions)
    for d in a.replay:
        report.extend(apply_replay(d, merged))
    # the terrains' textures last: the cut and the replays place arrays of equal lengths by guesswork
    packages = uc1terrain.FolderPackages(a.known, a.known_file, {
        os.path.splitext(name.replace('\\', '/').rsplit('/', 1)[-1])[0].lower():
            (lambda name=name: build(name, merged[name]['tables'], merged[name]['cuts']))
        for name in merged if not name.startswith('?')})
    types = None
    for path in sorted(results, key=lambda p: os.path.basename(p).lower()):
        out = results[path]
        if out['terrain'] and out['map'] in merged:
            types = types or uc1terrain.engine_types(packages)
            if types is None:
                report.append('%s: terrain textures left as cut (no Core.u and Engine.u known)' % (
                    os.path.basename(path)))
                continue
            report.extend(place_terrain(path, out['map'], merged, packages, types))
    # then the level's precache: the sections' textures by their order, and the textures not given one run
    for path in sorted(results, key=lambda p: os.path.basename(p).lower()):
        if results[path]['map'] in merged:
            report.extend(place_precache(path, results[path]['map'], merged, packages))
    held = holes(results, merged)
    written = 0
    for name in sorted(merged):
        m = merged[name]
        if name.startswith('?'):
            report.append('%s: not in the archive directory, not written' % name)
            continue
        rel = name.replace('\\', '/')
        dst = os.path.join(a.out, *rel.split('/'))
        # a map with an export the Xbox loaded and the cut did not place is not shipped; each package is in one
        # of the two places
        other = os.path.join(a.out, HELD, *rel.split('/'))
        if name in held:
            dst, other = other, dst
        if os.path.isfile(other):
            os.remove(other)
        pkg = build(name, m['tables'], m['cuts'])
        loadable = [i for i, e in enumerate(m['tables'][6]) if e[4] & uc2xpkg.RF_LoadRuntime and e[5]]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        pkg.write(dst + '.part')
        bad = check_lazy(dst + '.part', {i: c[1] for i, c in m['cuts'].items() if c[1]})
        if bad:
            m['conflicts'].append('lazy arrays whose SeekPos is not their end: exports %s' % ', '.join(
                str(i) for i in bad))
        os.replace(dst + '.part', dst)
        written += 1
        skipped = sum(c[2] for c in m['cuts'].values())
        good, paths = path_check(pkg)
        report.append('%s: %d of %d loadable exports from %d stream(s) (%s), %d bytes of skipped lazy arrays '
                      'written empty, %d conflicts%s' % (
                          rel, len([i for i in loadable if i in m['cuts']]), len(loadable), len(m['streams']),
                          ', '.join(m['streams']), skipped, len(m['conflicts']),
                          ', %d of %d ReachSpecs start at the NavigationPoint whose PathList holds them' % (
                              good, paths) if paths else ''))
        report.extend('    ' + c for c in m['conflicts'])
        if name in held:
            why = {'terrain': 'a terrain\'s, no pixels', 'mips': 'mips the Xbox read not found'}

            def note(n, w):
                parts = ([] if n == name else [n.replace('\\', '/').rsplit('/', 1)[-1]]) + ([why[w]] if w else [])
                return ' (%s)' % ', '.join(parts) if parts else ''
            report.append('    HELD BACK (written to %s/%s): %d objects the Xbox loaded are not placed whole: %s' % (
                HELD, rel, len(held[name]), ', '.join(
                    '%s %s%s' % (merged[n]['pkg'].export_class(i), merged[n]['pkg'].export_path(i), note(n, w))
                    for n, i, w in held[name])))
    for path, err in failed:
        report.append('%s: FAILED: %s' % (os.path.basename(path), err))
    os.makedirs(os.path.join(a.out, 'Maps'), exist_ok=True)
    with open(os.path.join(a.out, 'Maps', 'xbox-packages.txt'), 'w', newline='\n') as f:
        f.write('\n'.join(report) + '\n')
    print('%d packages written from %d streams, %d maps held back (%s/Maps), %d failed' % (
        written, len(results), len(held), HELD, len(failed)), flush=True)
    if failed:
        sys.exit('%d streams failed' % len(failed))


if __name__ == '__main__':
    main()
