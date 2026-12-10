#!/usr/bin/env python3
"""cook-lin-packages.py: rebuild the packages a disc holds only in its linear-load streams (.lin), in their own format,
merged across streams. Standard library only.

Input (read only):
  --in <dir>        a disc folder (System/*.lin) or an add-on folder (*.lin below it); repeatable
  --known <dir>     packages already on the disc, by their archive paths (an expanded module archive); repeatable
  --known-file <f>  one more such package (an add-on's loose package); repeatable

Output (--out <game folder>):
  Maps/<Map>.ut2, StaticMeshes/<Pkg>.usx    every package a stream holds that is not a known one, named by the stream's
                                             archive directory, written in its own format (ue2fmt.py profile)
  Maps/xbox-packages.txt                     per stream and per package what was found, merged and left out
  Held/Maps/<Map>.ut2                        a map held back: an export the Xbox loaded with it (one of the map's
                                             exports with a load flag, or one its loader queued from another package)
                                             was not placed; the report lists them. The game does not see this folder.

Each stream is cut by tools/ue2lin.py (one worker per stream, --jobs at a time; each start and end is a progress line,
cookprogress.py). A package several streams hold (a static mesh package several maps use) is merged: the tables must
be the same in every stream, and an export two streams hold must be the same bytes. Exports no stream holds (the
editor's, and those no map loaded) are written without data and flagged for no load context, so the engine never
creates them; arrays the loader skipped (a static mesh's RawTriangles, a texture's mips below its LOD) are written
empty. tools/cook.py runs it as one step of an archive disc's cook.

  tools/cook-lin-packages.py --in <disc> [--in <add-on>] --known <expanded archive> --out <game folder> [--jobs N]
                             [--only DM-Antalus,MenuLevel]
"""

import argparse
import concurrent.futures
import os
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cookprogress  # noqa: E402
import ue2fmt        # noqa: E402
import ue2lin        # noqa: E402
import uc2xpkg       # noqa: E402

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
    out = {'url': res.stream.url, 'recorded': res.stream.end - res.stream.start, 'known': rp.matcher.bytes,
           'unexplained': sum(b - a for a, b in rp.unexplained), 'how': how, 'settled': rp.settled,
           'missing': missing, 'mips': (rp.lazy_found, rp.lazy_missing), 'alone': rp.alone,
           'specs': rp.specs_found, 'map': rp.packages[0].name if rp.packages else None,
           'queued': sorted(set(rp.missing)), 'packages': {}}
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


def holes(results, merged):
    """The maps not to ship: {map package: [(package, export)]} of the exports their stream's loader read that no
    cut placed. Every export of a map with a load flag (all but the editor's brushes, models and polys) was loaded
    by the Xbox when it loaded the map, and so was every export of another package the loader queued for it."""
    held = {}
    for out in results.values():
        mp = out['map']
        if mp not in merged:
            continue
        m = merged[mp]
        got = {(mp, i) for i, e in enumerate(m['tables'][6]) if e[4] & uc2xpkg.RF_LoadRuntime and e[5] and
               i not in m['cuts']}
        got |= {(n, i) for n, i in out['queued'] if n in merged and i not in merged[n]['cuts']}
        if got:
            held[mp] = sorted(got)
    for name in {n for v in held.values() for n, _ in v}:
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
            report.append('    HELD BACK (written to %s/%s): %d exports the Xbox loaded are not placed: %s' % (
                HELD, rel, len(held[name]), ', '.join(
                    '%s %s%s' % (merged[n]['pkg'].export_class(i), merged[n]['pkg'].export_path(i),
                                 '' if n == name else ' (%s)' % n.replace('\\', '/').rsplit('/', 1)[-1])
                    for n, i in held[name])))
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
