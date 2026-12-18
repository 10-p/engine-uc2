#!/usr/bin/env python3
"""cook-audio.py: cook Unreal Championship 2's XACT audio project into the files UC2ALAudio plays.

Input (read only; --src <dir>): Epic's tree or the game's Xbox disc. The XACT project as text (Sounds/Avaris.xap),
the source WAVs it names (SoundData/, Music/; Epic's tree only) and the shipped Xbox banks (Sounds/*.xsb, *.xwb): a
cross-check, and the source of every wave whose WAV is not there (decoded from the .xwb by tools/uc2xwb.py; the
report lists them as XWB-SOURCE). From a disc every wave comes from the banks, music too (Sounds/M_<Song>.xwb:
Xbox ADPCM, or WMA decoded by ffmpeg).

Output (never committed; --out <dir>):
  Sounds/<WaveBankFile>.uc2wb    wave bank index (text): one line per wave entry
  Sounds/<WaveBankFile>.ogp      the wave bank's waves, each a complete Ogg Vorbis stream, concatenated
  Sounds/<SoundBank>.uc2cues     cue table (text): cues -> sounds -> tracks -> events -> variations
  Music/<Track>.ogg              one streamed Ogg Vorbis file per music track (Music/*.wav)
  Sounds/cook-report.txt         everything the cook did not understand, missing files, the .xsb cross-check
  .cache/                        per-wave encoder output, reused by the next cook when the source is unchanged
                                 (--cache <dir> puts it elsewhere, e.g. one cache for several cooks)

The formats are specified in docs/porting/analysis/audio.md ("Cooked format"). Usage:

  tools/cook-audio.py [--src <epic-sources or disc>] --out <dir> [--cache <dir>] [--jobs 6]
                      [--banks A_Music,A_Weapon] [--no-encode] [--quality 4] [--music-quality 5] [--no-xwb-sources]
                      [--packages <game folder>]

The waves taken from the shipped banks are decoded first, one bank per worker process, --jobs banks at a time; then
--jobs ffmpeg processes encode the sources. Every wave, sound, bank and cue table is a progress line
(cookprogress.py). tools/cook.py runs it as one step of a whole cook, with its --jobs.

Run it under the memory ceiling: <repo>/../bin/capped 4G 3600 -- tools/cook-audio.py
"""

import argparse
import collections
import concurrent.futures
import hashlib
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time

import cookprogress  # tools/cookprogress.py, beside this script
import uc2xsb    # tools/uc2xsb.py and uc2xwb.py, beside this script
import uc2xwb

FORMAT_VERSION = 1

# Entries whose project WAV is not the wave the Xbox shipped: taken from the shipped .xwb even though the WAV exists
# (the shipped wave wins). (wave bank file stem, entry index): reason.
XWB_PREFERRED = {
    ('A_ChemicalDawn', 7): 'Machine_Generator03: the tree\'s WAV has 55,808 frames; the project\'s play region '
                           '193,426 and the shipped entry 193,472',
}
LANGS = ('deu', 'fra', 'ita', 'spa')


# ------------------------------------------------------------------------------------------------------------
# The .xap grammar
#
#   file      := item*
#   item      := assign | block
#   assign    := KEY '=' VALUE ';'          VALUE runs to the first line that ends with ';' (comments span lines)
#   block     := NAME NEWLINE '{' item* '}'  NAME and the braces each stand on their own line
#
# Keys repeat (Deviation appears three times in a Mapping), so a node keeps its assignments in order.
# ------------------------------------------------------------------------------------------------------------

class Node:
    __slots__ = ('name', 'line', 'items', 'children')

    def __init__(self, name, line):
        self.name, self.line, self.items, self.children = name, line, [], []

    def get(self, key, default=None):
        for k, v in self.items:
            if k == key:
                return v
        return default

    def getall(self, key):
        return [v for k, v in self.items if k == key]

    def kids(self, name):
        return [c for c in self.children if c.name == name]


class XapError(Exception):
    pass


def parse_xap(path):
    with open(path, 'rb') as f:
        text = f.read().decode('latin-1')
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    root = Node('<root>', 0)
    stack = [root]
    pending = None          # (name, line) of a block name waiting for its '{'
    value = None            # (key, parts, line) of an assignment still waiting for its ';'
    for no, raw in enumerate(lines, 1):
        s = raw.strip()
        if value is not None:
            value[1].append(s)
            if s.endswith(';'):
                v = '\n'.join(value[1])[:-1].rstrip()
                stack[-1].items.append((value[0], v))
                value = None
            continue
        if not s:
            continue
        if s == '{':
            if pending is None:
                raise XapError('line %d: "{" without a block name' % no)
            node = Node(pending[0], pending[1])
            stack[-1].children.append(node)
            stack.append(node)
            pending = None
            continue
        if s == '}':
            if pending is not None:
                raise XapError('line %d: block name "%s" (line %d) without "{"' % (no, pending[0], pending[1]))
            if len(stack) == 1:
                raise XapError('line %d: unbalanced "}"' % no)
            stack.pop()
            continue
        if pending is not None:
            raise XapError('line %d: block name "%s" (line %d) not followed by "{"' % (no, pending[0], pending[1]))
        m = re.match(r'^([^=]+?)\s*=\s*(.*)$', s)
        if m:
            key, rest = m.group(1), m.group(2)
            if rest.endswith(';'):
                stack[-1].items.append((key, rest[:-1].rstrip()))
            else:
                value = (key, [rest], no)
            continue
        pending = (s, no)
    if value is not None:
        raise XapError('line %d: value of "%s" never ends with ";"' % (value[2], value[0]))
    if pending is not None or len(stack) != 1:
        raise XapError('end of file inside a block')
    return root


# What every block may contain. 'use' = the cook carries it into the cooked data; 'info' = bookkeeping of the
# authoring tool, deliberately dropped (timestamps, comments, alignment of the Xbox bank files).
SCHEMA = {
    '<root>': ({'Signature': 'use', 'Version': 'use'},
               {'Options', 'Wave Bank', 'Sound Bank', 'Sound Group', 'Sound Category', 'Sound Layer'}),
    'Options': ({}, set()),
    'Wave Bank': ({'Name': 'use', 'Bank File': 'use', 'Alignment': 'info', 'Streaming': 'use', 'Compact': 'info',
                   'Bank Last Modified Low': 'info', 'Bank Last Modified High': 'info',
                   'Header Last Modified Low': 'info', 'Header Last Modified High': 'info'}, {'Entry'}),
    'Wave Bank/Entry': ({'Name': 'use', 'File': 'use', 'ADPCM Filter': 'info', 'Format Tag': 'use', 'Channels': 'use',
                         'Sampling Rate': 'use', 'Bits Per Sample': 'use', 'Play Region Offset': 'use',
                         'Play Region Length': 'use', 'Loop Region Offset': 'use', 'Loop Region Length': 'use',
                         'File Type': 'use', 'Last Modified Low': 'info', 'Last Modified High': 'info'}, set()),
    'Sound Group': ({'Name': 'use', 'Volume': 'use'}, set()),
    'Sound Category': ({'Name': 'use'}, set()),
    'Sound Layer': ({'Name': 'use'}, set()),
    'Sound Bank': ({'Name': 'use', 'Bank File': 'use', 'Bank Last Modified Low': 'info',
                    'Bank Last Modified High': 'info', 'Header Last Modified Low': 'info',
                    'Header Last Modified High': 'info'}, {'Sound', 'Cue', 'Sound Template'}),
    'Sound Bank/Sound Template': ({'Name': 'info', '3D': 'info'}, {'3D'}),
    'Sound Bank/Sound Template/3D': ({k: 'info' for k in (
        'Mode', 'Inside Cone Angle', 'Outside Cone Angle', 'Cone Outside Volume', 'Minimum Distance',
        'Maximum Distance', 'Distance Factor', 'Rolloff Factor', 'Doppler Factor')}, set()),
    'Sound Bank/Cue': ({'Name': 'use', 'Comment': 'info', 'Queue': 'use'}, {'Sound'}),
    'Sound Bank/Cue/Sound': ({'Sound': 'use', 'Sound Index': 'use', 'Weight': 'use'}, set()),
    'Sound Bank/Sound': ({'Name': 'use', 'Priority': 'use', 'Volume': 'use', 'Pitch': 'use', 'Category': 'use',
                          'Group': 'use', 'Layer': 'use', 'Headroom Boost': 'use', '3D': 'use', 'I3DL2 Level': 'use',
                          'LFE Level': 'use', 'Parametric EQ': 'use', 'Comment': 'info'},
                         {'3D', 'Track', 'Parameter Control', 'Parametric EQ'}),
    'Sound Bank/Sound/3D': ({k: 'use' for k in (
        'Mode', 'Inside Cone Angle', 'Outside Cone Angle', 'Cone Outside Volume', 'Minimum Distance',
        'Maximum Distance', 'Distance Factor', 'Rolloff Factor', 'Doppler Factor')}, set()),
    'Sound Bank/Sound/Parametric EQ': ({'Gain': 'use', 'Q': 'use', 'Frequency': 'use'}, set()),
    'Sound Bank/Sound/Parameter Control': ({'Name': 'use'}, {'Mapping'}),
    'Sound Bank/Sound/Parameter Control/Mapping': ({'Type': 'use', 'Track Index': 'use', 'Deviation': 'use'},
                                                   {'Coordinates'}),
    'Sound Bank/Sound/Parameter Control/Mapping/Coordinates': ({'X': 'use', 'Y': 'use'}, set()),
    'Sound Bank/Sound/Track': ({'Name': 'use'}, {
        'Play with Pitch and Volume Variation', 'Set Volume', 'Set Pitch', 'Low-pass Filter',
        'Multi-function LFO', 'Pitch LFO', 'Pitch and Filter EG', 'Set MixBins', 'Loop Start'}),
    'Sound Bank/Sound/Track/Play with Pitch and Volume Variation': ({
        'Pitch Low': 'use', 'Pitch High': 'use', 'Volume Low': 'use', 'Volume High': 'use', 'Playlist Type': 'use',
        'Loop Count': 'use', 'Timestamp': 'use', 'New Variation on Loop': 'use', 'Variable Delay': 'use'},
        {'Registered Wave'}),
    'Sound Bank/Sound/Track/Play with Pitch and Volume Variation/Registered Wave': ({
        'Wave Bank': 'use', 'Wave Entry': 'use', 'Wave Entry Index': 'use', 'Weight': 'use'}, set()),
    'Sound Bank/Sound/Track/Set Volume': ({k: 'use' for k in (
        'Relative Value', 'Recurring', 'Loop Count', 'Type', 'Duration', 'Low', 'High', 'Timestamp', 'Variation')},
        set()),
    'Sound Bank/Sound/Track/Set Pitch': ({k: 'use' for k in (
        'Relative Value', 'Recurring', 'Loop Count', 'Type', 'Duration', 'Low', 'High', 'Timestamp', 'Variation')},
        set()),
    'Sound Bank/Sound/Track/Low-pass Filter': ({k: 'use' for k in (
        'Relative Value', 'Loop Count', 'Duration', 'Resonance High', 'Resonance Low', 'Frequency High',
        'Frequency Low', 'Timestamp', 'Recurring', 'Variation')}, set()),
    'Sound Bank/Sound/Track/Multi-function LFO': ({k: 'use' for k in (
        'Delay', 'Delta', 'Pitch Modulation', 'Filter Modulation', 'Amplitude Modulation', 'Timestamp')}, set()),
    'Sound Bank/Sound/Track/Pitch LFO': ({k: 'use' for k in ('Delay', 'Delta', 'Pitch Modulation', 'Timestamp')},
                                         set()),
    'Sound Bank/Sound/Track/Pitch and Filter EG': ({k: 'use' for k in (
        'Delay', 'Attack', 'Hold', 'Decay', 'Release', 'Sustain', 'Mode', 'Pitch Scale', 'Filter Cutoff',
        'Timestamp')}, set()),
    'Sound Bank/Sound/Track/Set MixBins': ({'Timestamp': 'use'}, {'MixBin'}),
    'Sound Bank/Sound/Track/Set MixBins/MixBin': ({'MixBin': 'use', 'Volume': 'use'}, set()),
    'Sound Bank/Sound/Track/Loop Start': ({'Loop Count': 'use', 'Outer Loop Count': 'use', 'Timestamp': 'use'},
                                          set()),
}


def check_schema(node, path, report, counts):
    known_keys, known_blocks = SCHEMA.get(path, (None, None))
    if known_keys is None:
        report.append('UNKNOWN block "%s" (line %d): not understood, its content is not cooked' % (path, node.line))
        return
    for k, _ in node.items:
        counts[(path, k)] += 1
        if k not in known_keys:
            report.append('UNKNOWN key "%s" in "%s" (line %d): not understood, not cooked' % (k, path, node.line))
    for c in node.children:
        cpath = c.name if path == '<root>' else path + '/' + c.name
        if c.name not in known_blocks:
            report.append('UNKNOWN block "%s" in "%s" (line %d): not understood, not cooked' % (c.name, path, c.line))
            continue
        check_schema(c, cpath, report, counts)


# ------------------------------------------------------------------------------------------------------------
# Values
# ------------------------------------------------------------------------------------------------------------

def num(v, default=0):
    if v is None:
        return default
    return int(v)


def fnum(v, default=0.0):
    if v is None:
        return default
    return float(v)


def fmtf(x):
    s = ('%.6f' % x).rstrip('0').rstrip('.')
    return s if s not in ('', '-0') else '0'


def esc(s):
    """Cooked text fields carry no spaces or '=': %XX-escape them (and '%' itself)."""
    out = []
    for ch in s:
        if ch in ' %=\t\n\r#' or ord(ch) < 32:
            out.append('%%%02X' % ord(ch))
        else:
            out.append(ch)
    return ''.join(out)


# ------------------------------------------------------------------------------------------------------------
# Source WAV/AIFF reading (header only)
# ------------------------------------------------------------------------------------------------------------

def read_wav_header(path):
    """Returns dict(kind, channels, rate, bits, frames, data_offset, data_bytes) or raises ValueError."""
    with open(path, 'rb') as f:
        d = f.read()
    if d[:4] == b'RIFF' and d[8:12] == b'WAVE':
        i = 12
        fmt = data = None
        while i + 8 <= len(d):
            cid = d[i:i + 4]
            ln = struct.unpack_from('<I', d, i + 4)[0]
            if cid == b'fmt ':
                tag, ch, rate, _, align, bits = struct.unpack_from('<HHIIHH', d, i + 8)
                fmt = (tag, ch, rate, align, bits)
            elif cid == b'data':
                data = (i + 8, min(ln, len(d) - i - 8))
            i += 8 + ln + (ln & 1)
        if not fmt or not data:
            raise ValueError('RIFF without fmt/data')
        tag, ch, rate, align, bits = fmt
        return dict(kind='wav', tag=tag, channels=ch, rate=rate, bits=bits,
                    frames=data[1] // max(1, align), data_offset=data[0], data_bytes=data[1], align=align)
    if d[:4] == b'FORM' and d[8:12] in (b'AIFF', b'AIFC'):
        i = 12
        comm = None
        ssnd = None
        while i + 8 <= len(d):
            cid = d[i:i + 4]
            ln = struct.unpack_from('>I', d, i + 4)[0]
            if cid == b'COMM':
                ch, frames, bits = struct.unpack_from('>hIh', d, i + 8)
                exp, mant = struct.unpack_from('>HQ', d, i + 16)
                rate = int(round(mant * 2.0 ** ((exp & 0x7fff) - 16383 - 63))) if mant else 0
                comm = (ch, frames, bits, rate)
            elif cid == b'SSND':
                ssnd = (i + 16, ln - 8)
            i += 8 + ln + (ln & 1)
        if not comm:
            raise ValueError('AIFF without COMM')
        ch, frames, bits, rate = comm
        return dict(kind='aiff', tag=0, channels=ch, rate=rate, bits=bits, frames=frames,
                    data_offset=ssnd[0] if ssnd else 0, data_bytes=ssnd[1] if ssnd else 0,
                    align=ch * ((bits + 7) // 8))
    raise ValueError('neither RIFF/WAVE nor AIFF')


class SourceIndex:
    """Case-insensitive file lookup below a root (the Xbox tools ran on Windows)."""

    def __init__(self, root):
        self.root = root
        self.map = {}
        for dirpath, _, files in os.walk(root):
            for fn in files:
                full = os.path.join(dirpath, fn)
                self.map[os.path.relpath(full, root).replace(os.sep, '/').lower()] = full

    def find(self, rel):
        return self.map.get(rel.replace('\\', '/').lower())


# ------------------------------------------------------------------------------------------------------------
# The model
# ------------------------------------------------------------------------------------------------------------

class WaveEntry:
    def __init__(self, bank, index, node):
        self.bank, self.index = bank, index
        self.name = node.get('Name')
        self.file = node.get('File')
        self.format_tag = num(node.get('Format Tag'))
        self.channels = num(node.get('Channels'))
        self.rate = num(node.get('Sampling Rate'))
        self.play_offset = num(node.get('Play Region Offset'))
        self.play_length = num(node.get('Play Region Length'))
        self.loop_offset = num(node.get('Loop Region Offset'))
        self.loop_length = num(node.get('Loop Region Length'))
        self.file_type = num(node.get('File Type'))
        self.source = None      # resolved path
        self.src_label = None   # what the index's src= says when the source is not a project file
        self.header = None
        self.missing = None     # reason
        self.loop = (0, 0)      # loop region in sample frames (start, length)
        self.ogg = None         # encoded cache file
        self.track = None       # music: the track name (Music/<track>.ogg), from the entry's file name
        self.data = None        # music: the track's file, relative to Sounds/
        self.offset = self.size = 0


class WaveBank:
    def __init__(self, node):
        self.name = node.get('Name')
        self.bank_file = node.get('Bank File')
        self.stem = os.path.splitext(self.bank_file)[0]
        self.streaming = num(node.get('Streaming'))
        self.lang = ''
        for lang in LANGS:
            if self.stem.lower().endswith('_' + lang) and self.stem[:-4] == self.name:
                self.lang = lang
        self.entries = [WaveEntry(self, i, e) for i, e in enumerate(node.kids('Entry'))]
        self.music = all(e.file and e.file.replace('\\', '/').lower().startswith('../music/') for e in self.entries) \
            and bool(self.entries)
        self.from_binary = num(node.get('From Binary'))     # rebuilt from a shipped .xsb/.xwb (shipped_only_banks)


def build_sound(node, report, bankname):
    s = collections.OrderedDict()
    s['name'] = node.get('Name')
    # No Priority key = 255 (the least important): the shipped .xsb stores 255 for every one of the 674 sounds
    # without the key (0 would be the most important).
    s['priority'] = num(node.get('Priority'), 255)
    s['volume'] = num(node.get('Volume'))
    s['pitch'] = num(node.get('Pitch'))
    s['category'] = node.get('Category', '-')
    s['group'] = node.get('Group', '-')
    s['layer'] = node.get('Layer', '-')
    s['headroomboost'] = num(node.get('Headroom Boost'))
    s['i3dl2'] = num(node.get('I3DL2 Level'))
    s['lfe'] = num(node.get('LFE Level'))
    s['is3d'] = num(node.get('3D'))
    s['eq'] = num(node.get('Parametric EQ'))
    d3 = node.kids('3D')
    if s['is3d'] and not d3:
        report.append('Sound %s\\%s: 3D = 1 without a 3D block (DirectSound defaults used)' % (bankname, s['name']))
    if d3 and not s['is3d']:
        report.append('Sound %s: a 3D block but 3D is not set (block cooked, sound stays 2D)' % s['name'])
    s['3d'] = None
    if d3:
        b = d3[0]
        s['3d'] = collections.OrderedDict([
            ('mode', num(b.get('Mode'))), ('cone_in', num(b.get('Inside Cone Angle'), 360)),
            ('cone_out', num(b.get('Outside Cone Angle'), 360)), ('cone_vol', num(b.get('Cone Outside Volume'))),
            ('min', fnum(b.get('Minimum Distance'), 1.0)), ('max', fnum(b.get('Maximum Distance'), 1e9)),
            ('distfactor', fnum(b.get('Distance Factor'), 1.0)), ('rolloff', fnum(b.get('Rolloff Factor'), 1.0)),
            ('doppler', fnum(b.get('Doppler Factor'), 1.0))])
    eq = node.kids('Parametric EQ')
    s['eqparams'] = (num(eq[0].get('Gain')), num(eq[0].get('Q')), num(eq[0].get('Frequency'))) if eq else None
    s['rpcs'] = []
    for pc in node.kids('Parameter Control'):
        for mp in pc.kids('Mapping'):
            pts = [(num(c.get('X')), num(c.get('Y'))) for c in mp.kids('Coordinates')]
            s['rpcs'].append(dict(name=pc.get('Name'), type=num(mp.get('Type')), track=num(mp.get('Track Index')),
                                  deviation=[num(x) for x in mp.getall('Deviation')], points=pts))
        if not pc.kids('Mapping'):
            report.append('Sound %s: parameter control "%s" without a mapping' % (s['name'], pc.get('Name')))
    s['tracks'] = []
    for t in node.kids('Track'):
        tr = dict(name=t.get('Name', '-'), events=[])
        for ev in t.children:
            e = collections.OrderedDict()
            ts = num(ev.get('Timestamp'))
            if ev.name == 'Play with Pitch and Volume Variation':
                e['kind'] = 'play'
                e['time'] = ts
                e['delay'] = num(ev.get('Variable Delay'))
                e['loops'] = num(ev.get('Loop Count'))
                e['newvar'] = num(ev.get('New Variation on Loop'))
                e['playlist'] = num(ev.get('Playlist Type'))
                e['pitch'] = (num(ev.get('Pitch Low')), num(ev.get('Pitch High')))
                e['vol'] = (num(ev.get('Volume Low')), num(ev.get('Volume High')))
                e['waves'] = []
                for rw in ev.kids('Registered Wave'):
                    e['waves'].append(dict(bank=rw.get('Wave Bank'), entry=num(rw.get('Wave Entry Index')),
                                           name=rw.get('Wave Entry'), weight=num(rw.get('Weight'), -1)))
                if not e['waves']:
                    report.append('Sound %s: play event without any wave' % s['name'])
            elif ev.name in ('Set Volume', 'Set Pitch'):
                e['kind'] = 'setvol' if ev.name == 'Set Volume' else 'setpitch'
                e['time'] = ts
                variation, fade = num(ev.get('Variation')), num(ev.get('Recurring'))
                lo, hi = num(ev.get('Low')), num(ev.get('High'))
                e['mode'] = 'random' if variation else ('fade' if fade else 'set')
                if variation and fade:
                    report.append('Sound %s: %s with both Variation and Recurring (taken as random)' % (s['name'], ev.name))
                if e['mode'] == 'set' and lo != hi:
                    report.append('Sound %s: %s sets %d but High is %d (High ignored)' % (s['name'], ev.name, lo, hi))
                e['relative'] = num(ev.get('Relative Value'))
                e['type'] = num(ev.get('Type'))
                e['steps'] = num(ev.get('Loop Count'))
                e['dur'] = num(ev.get('Duration'))
                e['lo'], e['hi'] = lo, hi
            elif ev.name == 'Low-pass Filter':
                e['kind'] = 'lpf'
                e['time'] = ts
                e['relative'] = num(ev.get('Relative Value'))
                e['mode'] = 'random' if num(ev.get('Variation')) else ('fade' if num(ev.get('Recurring')) else 'set')
                e['steps'] = num(ev.get('Loop Count'))
                e['dur'] = num(ev.get('Duration'))
                e['freq'] = (num(ev.get('Frequency Low')), num(ev.get('Frequency High')))
                e['res'] = (num(ev.get('Resonance Low')), num(ev.get('Resonance High')))
            elif ev.name == 'Multi-function LFO':
                e['kind'] = 'lfo'
                e['time'] = ts
                e['delay'] = num(ev.get('Delay'))
                e['delta'] = num(ev.get('Delta'))
                e['pitchmod'] = num(ev.get('Pitch Modulation'))
                e['filtermod'] = num(ev.get('Filter Modulation'))
                e['ampmod'] = num(ev.get('Amplitude Modulation'))
            elif ev.name == 'Pitch LFO':
                e['kind'] = 'pitchlfo'
                e['time'] = ts
                e['delay'] = num(ev.get('Delay'))
                e['delta'] = num(ev.get('Delta'))
                e['pitchmod'] = num(ev.get('Pitch Modulation'))
            elif ev.name == 'Pitch and Filter EG':
                e['kind'] = 'eg'
                e['time'] = ts
                for k in ('Delay', 'Attack', 'Hold', 'Decay', 'Release', 'Sustain', 'Mode', 'Pitch Scale',
                          'Filter Cutoff'):
                    e[k.lower().replace(' ', '')] = num(ev.get(k))
            elif ev.name == 'Set MixBins':
                e['kind'] = 'mixbins'
                e['time'] = ts
                e['bins'] = [(num(m.get('MixBin')), num(m.get('Volume'))) for m in ev.kids('MixBin')]
            elif ev.name == 'Loop Start':
                e['kind'] = 'loopstart'
                e['time'] = ts
                e['count'] = num(ev.get('Loop Count'))
                e['outer'] = num(ev.get('Outer Loop Count'))
            else:
                continue    # reported by the schema check
            tr['events'].append(e)
        plays = [e for e in tr['events'] if e['kind'] == 'play']
        if len(plays) != 1:
            report.append('Sound %s: track with %d play events' % (s['name'], len(plays)))
        s['tracks'].append(tr)
    if not s['tracks']:
        report.append('Sound %s\\%s: no track (silent sound)' % (bankname, s['name']))
    return s


class SoundBank:
    def __init__(self, node, report):
        self.name = node.get('Name')
        self.bank_file = node.get('Bank File')
        self.sounds = [build_sound(n, report, self.name) for n in node.kids('Sound')]
        self.by_name = {s['name']: i for i, s in enumerate(self.sounds)}
        self.cues = []
        for i, c in enumerate(node.kids('Cue')):
            refs = []
            for cs in c.kids('Sound'):
                idx = num(cs.get('Sound Index'), -1)
                nm = cs.get('Sound')
                if not (0 <= idx < len(self.sounds)) or self.sounds[idx]['name'] != nm:
                    fixed = self.by_name.get(nm)
                    report.append('Cue %s\\%s: Sound Index %d does not name sound "%s"; %s' % (
                        self.name, c.get('Name'), idx, nm,
                        'using the sound of that name (index %d)' % fixed if fixed is not None else 'dropped'))
                    if fixed is None:
                        continue
                    idx = fixed
                refs.append((idx, num(cs.get('Weight'), -1)))
            if not refs:
                report.append('Cue %s: no sound (cooked as a silent cue)' % c.get('Name'))
            self.cues.append(dict(name=c.get('Name'), sounds=refs, queue=num(c.get('Queue'))))


# ------------------------------------------------------------------------------------------------------------
# Durations (XACT_SOUNDCUE_PROPERTIES.dwLength in ms; 0xFFFFFFFF for infinite loops, written as -1)
# ------------------------------------------------------------------------------------------------------------

def sound_length_ms(sound, wavebanks_by_name):
    longest = 0
    for t in sound['tracks']:
        tlen = 0
        for e in t['events']:
            if e['kind'] != 'play':
                end = e['time'] + e.get('dur', 0)
                tlen = max(tlen, end)
                continue
            if e['loops'] == 65535:
                return -1
            wl = 0
            for w in e['waves']:
                wb = wavebanks_by_name.get(w['bank'])
                if wb and 0 <= w['entry'] < len(wb.entries):
                    ent = wb.entries[w['entry']]
                    if ent.header and ent.header['rate']:
                        wl = max(wl, 1000.0 * ent.header['frames'] / ent.header['rate'])
            tlen = max(tlen, e['time'] + e['delay'] + wl * (e['loops'] + 1))
        if any(e['kind'] == 'loopstart' and e['count'] == 65535 for e in t['events']):
            return -1
        longest = max(longest, tlen)
    return int(round(longest))


def sound_loops(sound):
    """XACT_SOUNDCUE_PROPERTIES.dwLoopCount: the highest loop count of all tracks."""
    hi = 0
    for t in sound['tracks']:
        for e in t['events']:
            if e['kind'] == 'play':
                hi = max(hi, e['loops'])
            if e['kind'] == 'loopstart':
                hi = max(hi, e['count'])
    return hi


# ------------------------------------------------------------------------------------------------------------
# .xsb name table (Xbox sound bank, format version 11) - cross-check only
#
#   0x00 'SDBK'  u16 version (11)  u16 checksum
#   0x08 u32 offset of the wave bank name table (16-byte names)    0x0C..0x14 u32 offsets of later tables
#   0x18 u16 0   u16 hash table size (>= 16)   u16 sound count   u16 cue count   u16 ?   u16 wave bank count
#   0x28 16-byte bank name
#   0x38 cue entries, 20 bytes each: u16 flags, u16 sound index, u32 name offset, ... (names NUL-terminated)
# ------------------------------------------------------------------------------------------------------------

def read_xsb(path):
    with open(path, 'rb') as f:
        d = f.read()
    try:
        ver, wbtab, _, _, nsounds, ncues, _, nwb, raw_name, cue0, cuesize = uc2xsb.header(d, path)
    except uc2xsb.XsbError as ex:
        raise ValueError(str(ex))
    name = raw_name.split(b'\0')[0].decode('latin-1')
    cues = []
    for i in range(ncues):
        fl, sidx, noff = struct.unpack_from('<HHI', d, cue0 + cuesize * i)
        if not (0 < noff < len(d)):
            raise ValueError('cue %d: name offset 0x%x outside the file' % (i, noff))
        cues.append((d[noff:d.index(b'\0', noff)].decode('latin-1'), sidx))
    wbs = [d[wbtab + 16 * i: wbtab + 16 * i + 16].split(b'\0')[0].decode('latin-1') for i in range(nwb)]
    return dict(version=ver, name=name, sounds=nsounds, cues=cues, wavebanks=wbs)


# ------------------------------------------------------------------------------------------------------------
# .xwb (Xbox wave bank, XDK xactwb.h version 3): tools/uc2xwb.py reads the entry table (cross-check) and decodes
# the waves whose source WAV is missing from the project (Xbox ADPCM -> 16-bit PCM WAV in the cache).
# ------------------------------------------------------------------------------------------------------------

def read_xwb(path):
    try:
        b = uc2xwb.read_xwb(path)
    except uc2xwb.XwbError as ex:
        raise ValueError(str(ex))
    return dict(version=b['version'], name=b['name'], flags=b['flags'],
                ents=[dict(length=e['length'], tag=e['tag'], ch=e['channels'], rate=e['rate'], frames=e['frames'])
                      for e in b['entries']])


_xwb_cache = {}


def read_xwb_cached(path):
    """uc2xwb.read_xwb, keeping the last bank read: entries are decoded bank by bank."""
    if path not in _xwb_cache:
        _xwb_cache.clear()
        _xwb_cache[path] = uc2xwb.read_xwb(path)
    return _xwb_cache[path]


def source_from_xwb(xwb_path, wb, e, cache_dir):
    """Decodes entry e of the shipped bank to <cache>/xwb/<bank>.<index>.wav, cut to the project's play region
    (the source's length; ADPCM pads to 64 frames). Returns (path, note) or (None, reason)."""
    return shipped_wave(xwb_path, wb.stem, e.index, e.channels, e.rate, e.play_length, cache_dir)


def shipped_wave(xwb_path, stem, index, channels, rate_want, play_length, cache_dir):
    """source_from_xwb on the entry's fields."""
    try:
        bank = read_xwb_cached(xwb_path)
    except uc2xwb.XwbError as ex:
        return None, str(ex)
    if index >= len(bank['entries']):
        return None, 'entry %d not in the shipped bank (%d entries)' % (index, len(bank['entries']))
    xe = bank['entries'][index]
    if xe['channels'] != channels or xe['rate'] != rate_want:
        return None, 'shipped entry is %d ch %d Hz, the project says %d ch %d Hz' % (
            xe['channels'], xe['rate'], channels, rate_want)
    try:
        rate, ch, samples = uc2xwb.decode_entry(bank, index)
    except uc2xwb.XwbError as ex:
        return None, str(ex)
    decoded = len(samples) // ch
    frames = decoded
    if play_length:
        want = play_length // (2 * ch)        # the project's play region: 16-bit source bytes
        if want > decoded:
            return None, 'the project says %d frames, the shipped entry has %d' % (want, decoded)
        frames = want
    samples = samples[:frames * ch]
    out = os.path.join(cache_dir, 'xwb', '%s.%d.wav' % (stem, index))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    uc2xwb.write_wav(out + '.part', rate, ch, samples)
    os.replace(out + '.part', out)
    peak, clipped, rms = uc2xwb.stats(samples)
    return out, '%s %d ch %d Hz, %d bytes, %d frames decoded, %d kept (the project\'s play region), peak %d, ' \
        '%d samples at full scale, RMS %.1f dBFS' % (uc2xwb.TAG_NAMES.get(xe['tag'], '?'), ch, rate, xe['length'],
                                                     decoded, frames, peak, clipped, rms)


# ------------------------------------------------------------------------------------------------------------
# Banks that ship as .xsb/.xwb but are not in the project (A_Vehicle: 31 vehicle cues of cut content). The .xsb is
# read by tools/uc2xsb.py (plain sounds only, checked against the project's 78 banks by
# tools/dev/audio-xsb-verify.py) and turned into the project's own blocks, so the rest of the cook treats them like
# any other bank. Waves: SoundData/<bank>/<cue leaf>.wav when it exists and matches the shipped wave, else the
# shipped wave decoded.
# ------------------------------------------------------------------------------------------------------------

def mknode(name, items, children=()):
    n = Node(name, 0)
    n.items = [(k, str(v)) for k, v in items]
    n.children = list(children)
    return n


def shipped_only_banks(root, sounds_dir, say):
    """Adds a 'Wave Bank' and a 'Sound Bank' block to root for every shipped .xsb the project lacks."""
    known = {os.path.splitext(n.get('Bank File'))[0].lower() for n in root.kids('Sound Bank')}
    known_wb = {os.path.splitext(n.get('Bank File'))[0].lower() for n in root.kids('Wave Bank')}
    cats = tuple(c.get('Name') for c in root.kids('Sound Category'))
    lays = tuple(c.get('Name') for c in root.kids('Sound Layer'))
    for fn in sorted(os.listdir(sounds_dir)):
        stem, ext = os.path.splitext(fn)
        if ext.lower() != '.xsb' or stem.lower() in known:
            continue
        try:
            x = uc2xsb.read_xsb(os.path.join(sounds_dir, fn), cats, lays)
            if len(x['wavebanks']) != 1 or x['wavebanks'][0].lower() != stem.lower() or stem.lower() in known_wb:
                raise uc2xsb.XsbUnsupported('wave banks %s (one of its own name is read)' % ','.join(x['wavebanks']))
            xwb = uc2xwb.read_xwb(os.path.join(sounds_dir, stem + '.xwb'))
        except (uc2xsb.XsbError, uc2xwb.XwbError, OSError) as ex:
            say('SHIPPED-ONLY %s: not cooked (%s)' % (fn, ex))
            continue
        # Wave entry names: the leaf of the first cue whose sound plays the entry (the .xwb carries no names).
        names = {}
        for s in x['sounds']:
            for tr in s['tracks']:
                for ev in tr:
                    names.setdefault(ev['entry'], s['name'].split('\\')[-1])
        entries = []
        for e in xwb['entries']:
            leaf = names.get(e['index'], 'Entry%d' % e['index'])
            entries.append(mknode('Entry', [
                ('Name', '%s\\%s' % (x['name'], leaf)), ('File', '..\\SoundData\\%s\\%s.wav' % (x['name'], leaf)),
                ('Format Tag', 0), ('Channels', e['channels']), ('Sampling Rate', e['rate']), ('Bits Per Sample', 16)]))
        root.children.append(mknode('Wave Bank', [('Name', xwb['name']), ('Bank File', stem + '.xwb'),
                                                  ('Streaming', 0), ('From Binary', 1)], entries))
        sounds = []
        for s in x['sounds']:
            items = [('Name', s['name']), ('Priority', s['priority']), ('Volume', s['volume']), ('Pitch', s['pitch']),
                     ('Headroom Boost', s['headroomboost']), ('3D', s['is3d'])]
            if s['category'] != '-':
                items.append(('Category', s['category']))
            if s['layer'] != '-':
                items.append(('Layer', s['layer']))
            if s['i3dl2_flag']:
                items.append(('I3DL2 Level', -300))     # the project's value on 733 of the 734 flagged sounds
            kids = []
            if s['d3']:
                d = s['d3']
                kids.append(mknode('3D', [('Mode', d['mode']), ('Inside Cone Angle', d['cone_in']),
                                          ('Outside Cone Angle', d['cone_out']), ('Cone Outside Volume', d['cone_vol']),
                                          ('Minimum Distance', d['min']), ('Maximum Distance', d['max']),
                                          ('Distance Factor', d['distfactor']), ('Rolloff Factor', d['rolloff']),
                                          ('Doppler Factor', d['doppler'])]))
            for tr in s['tracks']:
                evs = []
                for ev in tr:
                    leaf = names.get(ev['entry'], 'Entry%d' % ev['entry'])
                    evs.append(mknode('Play with Pitch and Volume Variation', [('Loop Count', ev['loops'])], [
                        mknode('Registered Wave', [('Wave Bank', ev['bank']), ('Wave Entry', '%s\\%s' % (
                            x['name'], leaf)), ('Wave Entry Index', ev['entry'])])]))
                kids.append(mknode('Track', [], evs))
            sounds.append(mknode('Sound', items, kids))
        cues = [mknode('Cue', [('Name', c['name'])], [mknode('Sound', [('Sound', x['sounds'][c['sound']]['name']),
                                                                       ('Sound Index', c['sound'])])])
                for c in x['cues']]
        root.children.append(mknode('Sound Bank', [('Name', x['name']), ('Bank File', fn)], sounds + cues))
        say('SHIPPED-ONLY %s: not in the project; read from the binary: %d sounds, %d cues, wave bank %s with %d '
            'entries (volumes are the round value inside the stored 1/16 interval; priority as stored)' % (
                fn, len(x['sounds']), len(x['cues']), xwb['name'], len(xwb['entries'])))
        for s in x['sounds']:
            say('SHIPPED-ONLY %s sound %s: priority %d volume %d (stored interval %d..%d] pitch %d category %s '
                '3d %d%s tracks %s' % (fn, s['name'], s['priority'], s['volume'], s['volume_range'][0],
                                       s['volume_range'][1], s['pitch'], s['category'], s['is3d'],
                                       ' min %g max %g rolloff %g' % (s['d3']['min'], s['d3']['max'],
                                                                      s['d3']['rolloff']) if s['d3'] else '',
                                       ';'.join(','.join('entry %d loops %d' % (ev['entry'], ev['loops']) for ev in tr)
                                                for tr in s['tracks'])))


def usound_report(folder, cues, say):
    """Every Sound object of the packages below folder (a game folder) against the cue names: the XACT subsystem
    plays a USound by its path name in upper case, localised first (<NAME>_DET, ...), then plain. A sound plays only
    when something refers to it: another package's import of it, or of a SoundGroup or ProceduralSound whose members
    (Sounds, BaseSound) lead to it; the report says which sounds without a cue anything refers to."""
    import uc2xpkg
    import ue2fmt
    langs = ('_DET', '_EST', '_FRT', '_ITT')
    have = {c.upper() for c in cues}
    sounds = {}                                 # Sound path -> 'cue', 'local:<langs>' or 'none'
    members = {}                                # SoundGroup / ProceduralSound path -> member paths
    used = collections.defaultdict(set)         # sound object path -> packages importing it
    for dirpath, _, files in sorted(os.walk(folder)):
        for fn in sorted(files):
            if not fn.lower().endswith(('.uax', '.u', '.ut2', '.utx', '.usx', '.ukx')):
                continue
            path = os.path.join(dirpath, fn)
            try:
                pkg = uc2xpkg.Package.load(path)
            except (uc2xpkg.FormatError, OSError, UnicodeDecodeError, struct.error) as ex:
                say('USOUND %s: not read (%s)' % (os.path.relpath(path, folder), ex))
                continue
            root = os.path.splitext(fn)[0]

            def full(ref):
                return (pkg.ref_path(ref) if ref < 0 else '%s.%s' % (root, pkg.ref_path(ref))).upper()
            for i, im in enumerate(pkg.imports):
                if pkg.name(im[1]) in ('Sound', 'SoundGroup', 'ProceduralSound'):
                    used[full(-i - 1)].add(fn)
            for i, e in enumerate(pkg.exports):
                cls = pkg.export_class(i)
                name = full(i + 1)
                if cls == 'Sound':
                    local = [lang for lang in langs if name + lang in have]
                    sounds[name] = 'cue' if name in have else 'local:' + ','.join(local) if local else 'none'
                elif cls in ('SoundGroup', 'ProceduralSound'):
                    refs = []
                    for t in ue2fmt.tags(pkg, e.data, e.flags):
                        r = ue2fmt.Reader(e.data, t.value_at)
                        if cls == 'SoundGroup' and t.name(pkg) == 'Sounds' and t.type == ue2fmt.ARRAY:
                            refs += [r.index() for _ in range(r.index())]
                        elif cls == 'ProceduralSound' and t.name(pkg) == 'BaseSound' and t.type == ue2fmt.OBJECT:
                            refs.append(r.index())
                    members[name] = [full(m) for m in refs if m]
    reached = collections.defaultdict(set)      # Sound path -> the imported objects that lead to it

    def walk(obj, top, seen):
        if obj in seen:
            return
        seen.add(obj)
        if obj in members:
            for m in members[obj]:
                walk(m, top, seen)
        else:
            reached[obj].add(top)
    for obj in used:
        walk(obj, obj, set())
    counts = collections.Counter()
    for name, state in sorted(sounds.items()):
        refs = sorted(set().union(*[used[r] for r in reached[name]])) if name in reached else []
        how = ('used by %s' % ', '.join(refs[:4]) + (' and %d more' % (len(refs) - 4) if len(refs) > 4 else '')
               if refs else 'nothing refers to it')
        if state == 'cue':
            counts['with a cue'] += 1
            continue
        counts['%s, %s' % ('with localised cues only' if state != 'none' else 'with no cue',
                           'used' if refs else 'unused')] += 1
        if state != 'none':
            say('USOUND %s: no cue in the international language, only %s (%s)' % (name, state[6:], how))
        else:
            say('USOUND %s: no cue, silent on the Xbox too (%s)' % (name, how))
    say('USounds of %s: %s; %d sound objects imported by packages' % (
        folder, ', '.join('%d %s' % (v, k) for k, v in sorted(counts.items())), len(used)))


def project_from_banks(sounds_dir, say):
    """The project of a disc that ships none (Unreal Championship): every .xsb of Sounds/ (version 5 too, read by
    tools/uc2xsb.py) with the wave banks it names, found among the .xwb by the name in their header. A wave entry is
    named after the first sound that plays it; a bank whose waves only Music sounds play is a music bank, each wave
    a track (Music/<Sound>.ogg)."""
    root = mknode('Project', [('Signature', 'from the shipped banks'), ('Version', '-')],
                  [mknode('Sound Category', [('Name', c)]) for c in ('Music', 'FX', 'Voice')])
    files = {}
    for fn in sorted(os.listdir(sounds_dir)):
        if fn.lower().endswith('.xwb'):
            files[uc2xwb.read_xwb(os.path.join(sounds_dir, fn))['name']] = fn
    for fn in sorted(os.listdir(sounds_dir)):
        if not fn.lower().endswith('.xsb'):
            continue
        x = uc2xsb.read_xsb(os.path.join(sounds_dir, fn), ('Music', 'FX', 'Voice'), ('0',))
        players = {}
        for s in x['sounds']:
            for tr in s['tracks']:
                for ev in tr:
                    players.setdefault((ev['bank'], ev['entry']), []).append(s)
        for wbname in x['wavebanks']:
            if wbname not in files:
                say('XSB %s: wave bank %s is not shipped' % (fn, wbname))
                continue
            xwb = uc2xwb.read_xwb(os.path.join(sounds_dir, files[wbname]))
            used = [players.get((wbname, e['index']), []) for e in xwb['entries']]
            music = all(u and all(s['category'] == 'Music' for s in u) for u in used)
            entries = []
            for e, u in zip(xwb['entries'], used):
                leaf = u[0]['name'] if u else 'Entry%d' % e['index']
                items = [('Name', '%s\\%s' % (wbname, leaf)),
                         ('File', '..\\Music\\%s.wav' % leaf if music else '..\\SoundData\\%s\\%s.wav' % (wbname, leaf)),
                         ('Format Tag', 0), ('Channels', e['channels']), ('Sampling Rate', e['rate']),
                         ('Bits Per Sample', 16)]
                if e['loop'] and e['loop'][1]:
                    # the entry's loop region (bytes of its own encoding) in bytes of the 16-bit wave it decodes to,
                    # the unit of a project's Loop Region
                    items += [('Loop Region Offset', uc2xwb.bank_frames(e, e['loop'][0]) * 2 * e['channels']),
                              ('Loop Region Length', uc2xwb.bank_frames(e, e['loop'][1]) * 2 * e['channels'])]
                entries.append(mknode('Entry', items))
            root.children.append(mknode('Wave Bank', [('Name', wbname), ('Bank File', files[wbname]),
                                                      ('Streaming', 1 if music else 0), ('From Binary', 1)], entries))
        sounds = []
        for s in x['sounds']:
            items = [('Name', s['name']), ('Priority', s['priority']), ('Volume', s['volume']), ('Pitch', s['pitch']),
                     ('Headroom Boost', s['headroomboost']), ('3D', s['is3d'])]
            if s['category'] != '-':
                items.append(('Category', s['category']))
            if s['layer'] != '-':
                items.append(('Layer', s['layer']))
            kids = []
            if s['d3']:
                d = s['d3']
                kids.append(mknode('3D', [('Mode', d['mode']), ('Inside Cone Angle', d['cone_in']),
                                          ('Outside Cone Angle', d['cone_out']), ('Cone Outside Volume', d['cone_vol']),
                                          ('Minimum Distance', d['min']), ('Maximum Distance', d['max']),
                                          ('Distance Factor', d['distfactor']), ('Rolloff Factor', d['rolloff']),
                                          ('Doppler Factor', d['doppler'])]))
            for tr in s['tracks']:
                evs = []
                for ev in tr:
                    leaf = players[(ev['bank'], ev['entry'])][0]['name']
                    evs.append(mknode('Play with Pitch and Volume Variation', [('Loop Count', ev['loops'])], [
                        mknode('Registered Wave', [('Wave Bank', ev['bank']), ('Wave Entry', '%s\\%s' % (
                            ev['bank'], leaf)), ('Wave Entry Index', ev['entry'])])]))
                kids.append(mknode('Track', [], evs))
            sounds.append(mknode('Sound', items, kids))
        cues = [mknode('Cue', [('Name', c['name'])], [mknode('Sound', [('Sound', x['sounds'][c['sound']]['name']),
                                                                       ('Sound Index', c['sound'])])])
                for c in x['cues']]
        root.children.append(mknode('Sound Bank', [('Name', x['name']), ('Bank File', fn)], sounds + cues))
        say('XSB %s: version %d, %d sounds, %d cues, %d wave banks' % (fn, x['version'], len(x['sounds']),
                                                                      len(x['cues']), len(x['wavebanks'])))
    return root


def music_from_xwb(xwb_path, wb, e, cache_dir):
    """A music track from its shipped bank (M_<Song>.xwb, one entry): Xbox ADPCM is decoded like any wave; WMA is
    stored as a whole ASF stream, which is taken out and decoded by ffmpeg to <cache>/xwb/<bank>.<index>.wav.
    Returns (path, note) or (None, reason)."""
    return shipped_music(xwb_path, wb.stem, e.index, e.channels, e.rate, e.play_length, cache_dir)


def shipped_music(xwb_path, stem, index, channels, rate, play_length, cache_dir):
    """music_from_xwb on the entry's fields."""
    try:
        bank = read_xwb_cached(xwb_path)
    except uc2xwb.XwbError as ex:
        return None, str(ex)
    if index >= len(bank['entries']):
        return None, 'entry %d not in the shipped bank (%d entries)' % (index, len(bank['entries']))
    xe = bank['entries'][index]
    if xe['tag'] != uc2xwb.TAG_WMA:
        return shipped_wave(xwb_path, stem, index, channels, rate, play_length, cache_dir)
    out = os.path.join(cache_dir, 'xwb', '%s.%d.wav' % (stem, index))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    asf = os.path.join(cache_dir, 'xwb', '%s.%d.wma' % (stem, index))
    with open(asf, 'wb') as f:
        f.write(bank['data'][xe['offset']:xe['offset'] + xe['length']])
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', asf, '-map_metadata', '-1',
           '-fflags', '+bitexact', '-flags:a', '+bitexact', '-c:a', 'pcm_s16le', '-f', 'wav', out + '.part']
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    os.remove(asf)
    if r.returncode != 0 or not os.path.exists(out + '.part'):
        return None, 'WMA not decoded: %s' % (r.stderr.decode('latin-1', 'replace').strip() or r.returncode)
    os.replace(out + '.part', out)
    return out, 'WMA %d ch %d Hz, %d bytes, decoded by ffmpeg' % (xe['channels'], xe['rate'], xe['length'])


def _decode_bank(job):
    """The waves of one shipped bank, in a worker process: [(index, (path, note))]."""
    xwb_path, stem, waves, cache_dir = job
    out = []
    for kind, number, total, label, index, channels, rate, play_length in waves:
        cookprogress.line('processing wave %d of %d: %s' % (number, total, label))
        decode = shipped_music if kind == 'music' else shipped_wave
        out.append((index, decode(xwb_path, stem, index, channels, rate, play_length, cache_dir)))
    return out


def decode_shipped(plan, xwb_files, cache_dir, jobs):
    """The waves the plan names decoded from their shipped banks, one bank per job, --jobs banks at a time:
    {(stem, index): (path, note)}."""
    total = sum(len(w) for w in plan.values())
    banks = cookprogress.Count('shipped bank', len(plan))
    out = {}
    number = 0
    with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as pool:
        futs = {}
        for stem, waves in plan.items():
            spec = []
            for kind, label, index, channels, rate, play_length in waves:
                number += 1
                spec.append((kind, number, total, label, index, channels, rate, play_length))
            futs[pool.submit(_decode_bank, (xwb_files[stem], stem, spec, cache_dir))] = (stem, time.time())
        for fut in concurrent.futures.as_completed(futs):
            stem, t0 = futs[fut]
            for index, result in fut.result():
                out[(stem, index)] = result
            banks.end('Sounds/%s.xwb' % stem, time.time() - t0, '%d waves' % len(plan[stem]))
    banks.done()
    return out


def check_against_xwb(xwb_path, wb, e, cache_dir):
    """For a bank rebuilt from the binary: does the WAV found by name hold the shipped wave? Returns (ok, note)."""
    try:
        bank = read_xwb_cached(xwb_path)
        _, ch, dec = uc2xwb.decode_entry(bank, e.index)
        _, sch, ref = uc2xwb.read_wav_pcm16(e.source)
    except uc2xwb.XwbError as ex:
        return False, str(ex)
    if sch != ch:
        return False, '%d channels, the shipped wave %d' % (sch, ch)
    pad = (len(dec) - len(ref)) // ch
    m = min(len(dec), len(ref))
    sig = sum(v * v for v in ref[:m])
    err = sum((a - b) * (a - b) for a, b in zip(dec[:m], ref[:m]))
    snr = 10 * math.log10(sig / err) if sig and err else 99.0
    note = 'SNR %.1f dB against the shipped wave, shipped - source = %d frames' % (snr, pad)
    return (0 <= pad < 64 and snr >= 8), note


# ------------------------------------------------------------------------------------------------------------
# Encoding
# ------------------------------------------------------------------------------------------------------------

def file_digest(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def encode(src, dst, quality):
    """ffmpeg -> Ogg Vorbis, sample rate and channel count kept, no metadata, bit-exact container."""
    # Byte-identical sources (the same WAV copied into several folders) share one cache file and may be
    # encoded by two workers at once: each writes its own temporary file, the last rename wins (same bytes).
    tmp = '%s.%d.part' % (dst, threading.get_ident())
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', src,
           '-map_metadata', '-1', '-fflags', '+bitexact', '-flags:a', '+bitexact',
           '-c:a', 'libvorbis', '-q:a', str(quality), '-f', 'ogg', tmp]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0 or not os.path.exists(tmp):
        return r.stderr.decode('latin-1', 'replace').strip() or 'ffmpeg failed (%d)' % r.returncode
    os.replace(tmp, dst)
    return None


def cached_encode(job):
    src, cache_dir, quality = job
    key = hashlib.sha1(('%s|q%s|v%d' % (file_digest(src), quality, FORMAT_VERSION)).encode()).hexdigest()
    dst = os.path.join(cache_dir, key[:2], key + '.ogg')
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        return src, dst, None, True
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    err = encode(src, dst, quality)
    return src, (None if err else dst), err, False


# ------------------------------------------------------------------------------------------------------------
# Writers
# ------------------------------------------------------------------------------------------------------------

def write_wavebank(wb, out_sounds, music_rel):
    lines = ['uc2wb %d' % FORMAT_VERSION]
    # a music bank of several tracks (Unreal Championship's MUSIC) names each wave's file
    per_wave = wb.music and len(wb.entries) > 1
    if wb.music:
        data = '-' if per_wave else music_rel.get(wb.name, '-')
        lines.append('bank name=%s file=%s lang=%s data=%s stream=1 entries=%d' % (
            esc(wb.name), esc(wb.bank_file), wb.lang or '-', esc(data), len(wb.entries)))
    else:
        lines.append('bank name=%s file=%s lang=%s data=%s stream=0 entries=%d' % (
            esc(wb.name), esc(wb.bank_file), wb.lang or '-', esc(wb.stem + '.ogp'), len(wb.entries)))
    for e in wb.entries:
        src = e.src_label or (os.path.basename(e.source) if e.source else esc(e.file.replace('\\', '/')))
        if e.missing:
            lines.append('wave index=%d name=%s missing=%s src=%s' % (e.index, esc(e.name), esc(e.missing), esc(src)))
            continue
        h = e.header
        lines.append('wave index=%d name=%s offset=%d size=%d rate=%d channels=%d frames=%d loop=%d,%d src=%s%s' % (
            e.index, esc(e.name), e.offset, e.size, h['rate'], h['channels'], h['frames'], e.loop[0], e.loop[1],
            esc(src), ' data=%s' % esc(e.data) if per_wave else ''))
    with open(os.path.join(out_sounds, wb.stem + '.uc2wb'), 'w', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')


def write_cues(sb, out_sounds, wavebanks_by_name, groups):
    L = ['uc2cues %d' % FORMAT_VERSION,
         'bank name=%s sounds=%d cues=%d' % (esc(sb.name), len(sb.sounds), len(sb.cues))]
    used_groups = sorted({s['group'] for s in sb.sounds if s['group'] != '-'})
    for g in used_groups:
        L.append('group name=%s volume=%d' % (esc(g), groups.get(g, 0)))
    for i, s in enumerate(sb.sounds):
        L.append('sound index=%d name=%s priority=%d volume=%d pitch=%d category=%s group=%s layer=%s '
                 'headroomboost=%d i3dl2=%d lfe=%d 3d=%d length=%d loops=%d' % (
                     i, esc(s['name']), s['priority'], s['volume'], s['pitch'], esc(s['category']), esc(s['group']),
                     esc(s['layer']), s['headroomboost'], s['i3dl2'], s['lfe'], s['is3d'],
                     sound_length_ms(s, wavebanks_by_name), sound_loops(s)))
        if s['3d']:
            d = s['3d']
            L.append(' 3d mode=%d cone_in=%d cone_out=%d cone_vol=%d min=%s max=%s distfactor=%s rolloff=%s '
                     'doppler=%s' % (d['mode'], d['cone_in'], d['cone_out'], d['cone_vol'], fmtf(d['min']),
                                     fmtf(d['max']), fmtf(d['distfactor']), fmtf(d['rolloff']), fmtf(d['doppler'])))
        if s['eqparams']:
            L.append(' eq enabled=%d gain=%d q=%d freq=%d' % ((s['eq'],) + s['eqparams']))
        for r in s['rpcs']:
            L.append(' rpc name=%s track=%d type=%d deviation=%s points=%s' % (
                esc(r['name']), r['track'], r['type'], ','.join(str(x) for x in r['deviation']) or '-',
                ','.join('%d:%d' % p for p in r['points'])))
        for ti, t in enumerate(s['tracks']):
            L.append(' track index=%d name=%s' % (ti, esc(t['name'])))
            for e in t['events']:
                k = e['kind']
                if k == 'play':
                    L.append('  play time=%d delay=%d loops=%d newvar=%d playlist=%d pitch=%d,%d volume=%d,%d '
                             'waves=%d' % (e['time'], e['delay'], e['loops'], e['newvar'], e['playlist'],
                                           e['pitch'][0], e['pitch'][1], e['vol'][0], e['vol'][1], len(e['waves'])))
                    for w in e['waves']:
                        L.append('   wave bank=%s entry=%d weight=%d name=%s' % (
                            esc(w['bank']), w['entry'], w['weight'], esc(w['name'] or '-')))
                elif k in ('setvol', 'setpitch'):
                    L.append('  %s time=%d mode=%s relative=%d type=%d steps=%d dur=%d lo=%d hi=%d' % (
                        k, e['time'], e['mode'], e['relative'], e['type'], e['steps'], e['dur'], e['lo'], e['hi']))
                elif k == 'lpf':
                    L.append('  lpf time=%d mode=%s relative=%d steps=%d dur=%d freq=%d,%d res=%d,%d' % (
                        e['time'], e['mode'], e['relative'], e['steps'], e['dur'], e['freq'][0], e['freq'][1],
                        e['res'][0], e['res'][1]))
                elif k == 'lfo':
                    L.append('  lfo time=%d delay=%d delta=%d pitchmod=%d filtermod=%d ampmod=%d' % (
                        e['time'], e['delay'], e['delta'], e['pitchmod'], e['filtermod'], e['ampmod']))
                elif k == 'pitchlfo':
                    L.append('  pitchlfo time=%d delay=%d delta=%d pitchmod=%d' % (
                        e['time'], e['delay'], e['delta'], e['pitchmod']))
                elif k == 'eg':
                    L.append('  eg time=%d delay=%d attack=%d hold=%d decay=%d release=%d sustain=%d mode=%d '
                             'pitchscale=%d filtercutoff=%d' % (
                                 e['time'], e['delay'], e['attack'], e['hold'], e['decay'], e['release'],
                                 e['sustain'], e['mode'], e['pitchscale'], e['filtercutoff']))
                elif k == 'mixbins':
                    L.append('  mixbins time=%d bins=%s' % (e['time'], ','.join('%d:%d' % b for b in e['bins'])))
                elif k == 'loopstart':
                    L.append('  loopstart time=%d count=%d outer=%d' % (e['time'], e['count'], e['outer']))
    for i, c in enumerate(sb.cues):
        L.append('cue index=%d name=%s queue=%d sounds=%s' % (
            i, esc(c['name']), c['queue'],
            ','.join('%d:%d' % (si, w) for si, w in c['sounds']) if c['sounds'] else '-'))
    with open(os.path.join(out_sounds, os.path.splitext(sb.bank_file)[0] + '.uc2cues'), 'w', newline='\n') as f:
        f.write('\n'.join(L) + '\n')


# ------------------------------------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------------------------------------

def main():
    here = os.path.dirname(os.path.abspath(__file__))
    work = os.path.abspath(os.path.join(here, '..', '..'))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--src', '--epic', dest='src',
                    default=os.environ.get('UC2_EPIC_SOURCES') or os.path.join(work, 'epic-sources', 'uc2-avaris-2226'),
                    help='Epic\'s tree or the Xbox disc (read only; default $UC2_EPIC_SOURCES or '
                         '<repo>/../epic-sources/uc2-avaris-2226)')
    ap.add_argument('--out', required=True, help='the folder the cooked Sounds/ and Music/ go to')
    ap.add_argument('--cache', default='', help='the encoder cache (default <out>/.cache)')
    ap.add_argument('--jobs', type=int, default=6, help='parallel ffmpeg encoders')
    ap.add_argument('--quality', default='4', help='libvorbis quality for sound effects and speech')
    ap.add_argument('--music-quality', default='5', help='libvorbis quality for music')
    ap.add_argument('--banks', default='', help='comma list of sound banks to cook (default: all)')
    ap.add_argument('--no-encode', action='store_true', help='parse, check and cross-check only')
    ap.add_argument('--no-xwb-sources', action='store_true',
                    help='do not decode a wave whose source WAV is missing from the shipped .xwb (the cook of '
                         '2026-10-04: such entries are cooked as missing and their cues are silent)')
    ap.add_argument('--packages', default='',
                    help='a game folder whose packages\' Sound objects are checked against the cues (report)')
    ap.add_argument('--no-shipped-only', action='store_true',
                    help='do not cook the shipped banks the project lacks (A_Vehicle), read from their .xsb/.xwb')
    ap.add_argument('--relink-localised', action='store_true',
                    help='re-order localised wave banks to the base bank by wave name (repairs Epic data; '
                         'off by default because the Xbox played them in their own order)')
    args = ap.parse_args()

    xap = os.path.join(args.src, 'Sounds', 'Avaris.xap')
    sounds_dir = os.path.join(args.src, 'Sounds')
    out_sounds = os.path.join(args.out, 'Sounds')
    out_music = os.path.join(args.out, 'Music')
    cache = args.cache or os.path.join(args.out, '.cache')
    for d in (out_sounds, out_music, cache):
        os.makedirs(d, exist_ok=True)

    report = []

    def say(msg):
        print(msg)
        report.append(msg)

    # --- parse + schema ----------------------------------------------------------------------------------
    unknown = []
    if os.path.isfile(xap):
        root = parse_xap(xap)
        counts = collections.Counter()
        check_schema(root, '<root>', unknown, counts)
    else:
        say('no %s: the project is read from the shipped banks' % xap)
        root = project_from_banks(sounds_dir, say)
    say('xap: %s, signature %s version %s' % (xap if os.path.isfile(xap) else sounds_dir, root.get('Signature'),
                                              root.get('Version')))
    say('xap: %d wave banks, %d sound banks, %d sound groups, %d categories, %d layers' % (
        len(root.kids('Wave Bank')), len(root.kids('Sound Bank')), len(root.kids('Sound Group')),
        len(root.kids('Sound Category')), len(root.kids('Sound Layer'))))
    say('schema: %d things not understood' % len(unknown))
    report.extend(unknown)

    groups = {g.get('Name'): num(g.get('Volume')) for g in root.kids('Sound Group')}
    say('groups: ' + ' '.join('%s=%d' % kv for kv in sorted(groups.items())))
    say('categories: ' + ' '.join(c.get('Name') for c in root.kids('Sound Category')))
    say('layers: ' + ' '.join(c.get('Name') for c in root.kids('Sound Layer')))

    # --- banks that ship but are not in the project ------------------------------------------------------------
    if not args.no_shipped_only:
        shipped_only_banks(root, sounds_dir, say)

    # --- wave banks + sources -------------------------------------------------------------------------------
    wavebanks = [WaveBank(n) for n in root.kids('Wave Bank')]
    by_file = {wb.stem: wb for wb in wavebanks}
    base_by_name = {}
    for wb in wavebanks:
        if not wb.lang:
            if wb.name in base_by_name:
                say('WAVE BANK name %s appears twice without a language suffix (%s, %s)' % (
                    wb.name, base_by_name[wb.name].bank_file, wb.bank_file))
            base_by_name[wb.name] = wb
    for wb in wavebanks:
        if wb.lang and wb.name not in base_by_name:
            say('WAVE BANK %s: localised bank without a base bank' % wb.bank_file)
        # a bank's name has at most 15 characters (a 16-byte field): a longer file name starts with it
        if not wb.lang and wb.stem != wb.name and not (len(wb.name) == 15 and wb.stem.startswith(wb.name)):
            say('WAVE BANK %s: file %s does not match its name' % (wb.name, wb.bank_file))

    src_index = SourceIndex(args.src)
    xwb_files = {os.path.splitext(f)[0]: os.path.join(sounds_dir, f) for f in os.listdir(sounds_dir)
                 if f.lower().endswith('.xwb')}
    missing = []
    from_xwb = []

    def tree_source(wb, e):
        """The entry's source in the tree, or None, and whether it is the demo tree's file found below this tree."""
        rel = os.path.normpath(os.path.join('Sounds', e.file.replace('\\', '/'))).replace(os.sep, '/')
        path = src_index.find(rel)
        outside = False
        if path is None and rel.startswith('../'):
            # "..\..\UC2Demo\SoundData\A_Liquid\X.wav": a file of the demo tree. The same relative path
            # below this tree's SoundData is tried (and reported) before calling it missing.
            m = re.search(r'(?i)/(SoundData/.*)$', rel)
            if m:
                path = src_index.find(m.group(1))
                outside = path is not None
        return path, outside

    def music_source(wb, e):
        # Music entries name ..\Music\<Track>.wma or .wav; the cook uses Music/<Track>.wav (the source),
        # else the shipped bank's track.
        e.track = os.path.splitext(os.path.basename(e.file.replace('\\', '/')))[0]
        return src_index.find('Music/%s.wav' % e.track)

    # The waves taken from the shipped banks (where the tree has no WAV, or one that is not the shipped wave),
    # decoded first, one bank per job.
    plan = collections.OrderedDict()
    if not args.no_xwb_sources:
        for wb in wavebanks:
            if wb.stem not in xwb_files:
                continue
            for e in wb.entries:
                path, _ = tree_source(wb, e)
                if wb.music:
                    kind = 'music' if music_source(wb, e) is None else None
                else:
                    kind = 'wave' if path is None or (wb.stem, e.index) in XWB_PREFERRED else None
                if kind:
                    plan.setdefault(wb.stem, []).append((kind, '%s entry %d (%s)' % (wb.bank_file, e.index, e.name),
                                                         e.index, e.channels, e.rate, e.play_length))
    shipped = decode_shipped(plan, xwb_files, cache, args.jobs) if plan else {}
    for wb in wavebanks:
        for e in wb.entries:
            path, outside = tree_source(wb, e)
            if outside:
                say('SOURCE %s\\%s: %s is outside the tree; using %s' % (
                    wb.bank_file, e.name, e.file, os.path.relpath(path, args.src)))
            if wb.music:
                path = music_source(wb, e)
                if path is None and not args.no_xwb_sources and wb.stem in xwb_files:
                    path, note = shipped[(wb.stem, e.index)]
                    if path:
                        e.src_label = 'xwb:%s.xwb:%d' % (wb.stem, e.index)
                        from_xwb.append((wb.bank_file, e.index, e.name, note))
                    else:
                        say('XWB-SOURCE %s entry %d %s: not decoded (%s)' % (wb.bank_file, e.index, e.name, note))
            # (Only where the tree has the WAV: on a disc every wave comes from the bank anyway.)
            preferred = XWB_PREFERRED.get((wb.stem, e.index)) if path else None
            if (path is None or preferred) and not wb.music and not args.no_xwb_sources and wb.stem in xwb_files:
                # No WAV in the project (or one that is not the shipped wave): the Xbox's own copy of the wave,
                # decoded from the shipped bank.
                xpath, note = shipped[(wb.stem, e.index)]
                if xpath:
                    path = xpath
                    e.src_label = 'xwb:%s.xwb:%d' % (wb.stem, e.index)
                    from_xwb.append((wb.bank_file, e.index, e.name,
                                     ('PREFERRED over the WAV of the tree (%s); ' % preferred if preferred else '') + note))
                else:
                    say('XWB-SOURCE %s entry %d %s: not decoded (%s)' % (wb.bank_file, e.index, e.name, note))
            if path is None:
                e.missing = 'no-file'
                missing.append((wb.bank_file, e.index, e.name, e.file))
                continue
            e.source = path
            try:
                e.header = read_wav_header(path)
            except ValueError as ex:
                e.missing = 'unreadable'
                missing.append((wb.bank_file, e.index, e.name, '%s (%s)' % (e.file, ex)))
                e.source = None
                continue
            h = e.header
            if not wb.music:
                if h['channels'] != e.channels or h['rate'] != e.rate:
                    say('SOURCE %s\\%s: xap says %d ch %d Hz, file has %d ch %d Hz (file wins)' % (
                        wb.bank_file, e.name, e.channels, e.rate, h['channels'], h['rate']))
                if h['kind'] == 'wav' and not e.src_label and not wb.from_binary and (
                        h['data_offset'] != e.play_offset or h['data_bytes'] != e.play_length):
                    say('SOURCE %s\\%s: play region %d+%d differs from the data chunk %d+%d' % (
                        wb.bank_file, e.name, e.play_offset, e.play_length, h['data_offset'], h['data_bytes']))
            if wb.from_binary and not e.src_label:
                ok, note = check_against_xwb(xwb_files[wb.stem], wb, e, cache)
                say('SHIPPED-ONLY %s entry %d %s: source %s, %s%s' % (
                    wb.bank_file, e.index, e.name, os.path.relpath(e.source, args.src), note,
                    '' if ok else ' (does not match: the shipped wave is used)'))
                if not ok:
                    path, note = source_from_xwb(xwb_files[wb.stem], wb, e, cache)
                    if not path:
                        e.missing, e.source, e.header = 'no-file', None, None
                        missing.append((wb.bank_file, e.index, e.name, note))
                        continue
                    e.source, e.src_label = path, 'xwb:%s.xwb:%d' % (wb.stem, e.index)
                    from_xwb.append((wb.bank_file, e.index, e.name, note))
                    e.header = h = read_wav_header(path)
            if e.loop_length:
                align = h['align'] or 1
                start, length = e.loop_offset // align, e.loop_length // align
                if start + length > h['frames']:
                    say('LOOP %s\\%s: loop region %d+%d frames beyond the %d frames of the wave (clamped)' % (
                        wb.bank_file, e.name, start, length, h['frames']))
                    length = max(0, h['frames'] - start)
                e.loop = (start, length)
    say('wave entries: %d in %d banks, %d without a usable source file, %d decoded from the shipped .xwb (%d of them '
        'preferred over an existing WAV)' % (sum(len(wb.entries) for wb in wavebanks), len(wavebanks), len(missing),
                                             len(from_xwb), sum(1 for m in from_xwb if m[3].startswith('PREFERRED'))))
    for m in from_xwb:
        say('XWB-SOURCE %s entry %d %s: %s, decoded from the shipped bank: %s' % (
            m[0], m[1], m[2], 'the tree\'s WAV is not the shipped wave' if m[3].startswith('PREFERRED') else
            'no WAV in the project', m[3]))
    for m in missing:
        say('MISSING %s entry %d %s <- %s' % m)

    # Localised banks must line up entry by entry with their base bank: a sound bank names a wave by its index
    # in the wave bank, and on the Xbox the localised .xwb simply replaces the base one at the same indices.
    misaligned = 0
    for wb in wavebanks:
        if not wb.lang or wb.name not in base_by_name:
            continue
        base = base_by_name[wb.name]
        if len(base.entries) != len(wb.entries):
            say('LOCALISED %s: %d entries, base %s has %d' % (wb.bank_file, len(wb.entries), base.bank_file,
                                                               len(base.entries)))
        leaf = lambda e: e.name.split('\\')[-1].lower()
        diff = [(a.index, a.name, b.name) for a, b in zip(base.entries, wb.entries) if leaf(a) != leaf(b)]
        misaligned += len(diff)
        for d in diff:
            say('LOCALISED %s entry %d is %s, base has %s' % (wb.bank_file, d[0], d[2], d[1]))
        if diff and args.relink_localised:
            # Optional repair (not the Xbox behaviour): put each localised wave at the index of the base wave
            # with the same leaf name; base waves without a localised twin keep the localised bank's entry.
            by_leaf = {leaf(e): e for e in wb.entries}
            order = [by_leaf.get(leaf(a)) for a in base.entries]
            if None not in order and len(set(id(e) for e in order)) == len(order):
                for i, e in enumerate(order):
                    e.index = i
                wb.entries = order
                say('LOCALISED %s: re-linked to the base order by name (--relink-localised)' % wb.bank_file)
            else:
                say('LOCALISED %s: cannot re-link by name (names do not pair up); left in Xbox order' % wb.bank_file)
    say('localised wave banks: %d entries sit at a different index than the base wave of the same name '
        '(kept in the Xbox order: %s)' % (misaligned, 'no, re-linked' if args.relink_localised else 'yes'))

    # --- sound banks ----------------------------------------------------------------------------------------
    soundbanks = [SoundBank(n, report) for n in root.kids('Sound Bank')]
    if args.banks:
        want = set(args.banks.split(','))
        soundbanks = [sb for sb in soundbanks if sb.name in want]
    nsounds = sum(len(sb.sounds) for sb in soundbanks)
    ncues = sum(len(sb.cues) for sb in soundbanks)
    say('sound banks: %d, sounds: %d, cues: %d' % (len(soundbanks), nsounds, ncues))

    # Which wave banks the cooked sound banks need; every variation checked against its wave bank.
    needed = set()
    unresolved = []
    playlist_types = collections.Counter()
    for sb in soundbanks:
        for s in sb.sounds:
            for t in s['tracks']:
                for e in t['events']:
                    if e['kind'] != 'play':
                        continue
                    playlist_types[e['playlist']] += 1
                    for w in e['waves']:
                        wb = base_by_name.get(w['bank'])
                        if wb is None:
                            unresolved.append('%s\\%s: wave bank %s does not exist' % (sb.name, s['name'], w['bank']))
                            continue
                        needed.add(wb.name)
                        if not (0 <= w['entry'] < len(wb.entries)):
                            unresolved.append('%s\\%s: entry %d outside wave bank %s' % (
                                sb.name, s['name'], w['entry'], w['bank']))
                        elif w['name'] and wb.entries[w['entry']].name != w['name']:
                            unresolved.append('%s\\%s: entry %d of %s is %s, the sound names %s' % (
                                sb.name, s['name'], w['entry'], w['bank'], wb.entries[w['entry']].name, w['name']))
    say('play events by playlist type: %s' % dict(sorted(playlist_types.items())))
    say('variation references not resolved: %d' % len(unresolved))
    report.extend('UNRESOLVED ' + u for u in unresolved)

    # Cue resolution: every cue -> its sounds -> at least one variation with a cooked (non-missing) wave.
    cue_ok = cue_silent = cue_partial = 0
    for sb in soundbanks:
        for c in sb.cues:
            good = total = 0
            for si, _ in c['sounds']:
                for t in sb.sounds[si]['tracks']:
                    for e in t['events']:
                        if e['kind'] != 'play':
                            continue
                        for w in e['waves']:
                            total += 1
                            wb = base_by_name.get(w['bank'])
                            if wb and 0 <= w['entry'] < len(wb.entries) and not wb.entries[w['entry']].missing:
                                good += 1
            if good == 0:
                cue_silent += 1
                say('CUE %s: no playable wave (%d variations, none cooked)' % (c['name'], total))
            elif good < total:
                cue_partial += 1
                say('CUE %s: %d of %d variations playable' % (c['name'], good, total))
            else:
                cue_ok += 1
    say('cues resolved (base language): %d fully, %d partly, %d with no playable wave' % (
        cue_ok, cue_partial, cue_silent))
    if args.packages:
        usound_report(args.packages, [c['name'] for sb in soundbanks for c in sb.cues], say)

    # --- .xsb cross-check -----------------------------------------------------------------------------------
    xsb_files = {os.path.splitext(f)[0]: os.path.join(sounds_dir, f) for f in os.listdir(sounds_dir)
                 if f.lower().endswith('.xsb')}
    xap_banks = {os.path.splitext(sb.bank_file)[0]: sb for sb in (SoundBank(n, []) for n in root.kids('Sound Bank'))}
    agree = 0
    for stem in sorted(set(xsb_files) | set(xap_banks)):
        if stem not in xap_banks:
            x = read_xsb(xsb_files[stem])
            say('XSB %s.xsb: not in the project (%d cues, %d sounds; cues: %s)' % (
                stem, len(x['cues']), x['sounds'], ', '.join(n for n, _ in x['cues'][:8])))
            continue
        if stem not in xsb_files:
            say('XSB %s: in the project, no shipped .xsb' % stem)
            continue
        sb = xap_banks[stem]
        try:
            x = read_xsb(xsb_files[stem])
        except ValueError as ex:
            say('XSB %s.xsb: unreadable (%s)' % (stem, ex))
            continue
        names_x = [n for n, _ in x['cues']]
        names_p = [c['name'] for c in sb.cues]
        diffs = []
        if x['name'] != sb.name:
            diffs.append('bank name %s vs %s' % (x['name'], sb.name))
        if len(names_x) != len(names_p):
            diffs.append('%d cues in .xsb, %d in project' % (len(names_x), len(names_p)))
        if x['sounds'] != len(sb.sounds):
            diffs.append('%d sounds in .xsb, %d in project' % (x['sounds'], len(sb.sounds)))
        only_x = sorted(set(names_x) - set(names_p))
        only_p = sorted(set(names_p) - set(names_x))
        if only_x:
            diffs.append('cues only in .xsb: ' + ', '.join(only_x))
        if only_p:
            diffs.append('cues only in project: ' + ', '.join(only_p))
        ref_wbs = []
        for s in sb.sounds:
            for t in s['tracks']:
                for e in t['events']:
                    for w in e.get('waves', []):
                        if w['bank'] not in ref_wbs:
                            ref_wbs.append(w['bank'])
        if sorted(x['wavebanks']) != sorted(ref_wbs):
            diffs.append('wave banks .xsb %s vs project %s' % (','.join(x['wavebanks']), ','.join(ref_wbs)))
        if diffs:
            say('XSB %s: ' % stem + '; '.join(diffs))
        else:
            agree += 1
    say('xsb cross-check: %d of %d project sound banks agree in name, cue names, cue count, sound count and '
        'wave banks' % (agree, len(xap_banks)))

    # --- .xwb cross-check: the shipped wave banks have the project's entries in the project's order ----------
    agree = 0
    for stem in sorted(set(xwb_files) - set(by_file)):
        say('XWB %s.xwb: not in the project' % stem)
    for wb in wavebanks:
        if wb.stem not in xwb_files:
            say('XWB %s: in the project, no shipped .xwb' % wb.bank_file)
            continue
        try:
            x = read_xwb(xwb_files[wb.stem])
        except ValueError as ex:
            say('XWB %s: unreadable (%s)' % (wb.bank_file, ex))
            continue
        diffs = []
        if x['name'] != wb.name:
            diffs.append('bank name %s' % x['name'])
        if len(x['ents']) != len(wb.entries):
            diffs.append('%d entries shipped, %d in project' % (len(x['ents']), len(wb.entries)))
        for e, xe in zip(wb.entries, x['ents']):
            h = e.header
            if not h:
                continue
            if xe['ch'] != h['channels'] or (xe['rate'] != h['rate'] and xe['rate'] != e.rate):
                diffs.append('entry %d %s: shipped %d ch %d Hz, source %d ch %d Hz' % (
                    e.index, e.name, xe['ch'], xe['rate'], h['channels'], h['rate']))
            elif xe['frames'] is not None and abs(xe['frames'] - h['frames']) > max(130, h['frames'] // 100) \
                    and not (wb.music):
                diffs.append('entry %d %s: shipped %d frames, source %d' % (e.index, e.name, xe['frames'],
                                                                         h['frames']))
        if diffs:
            say('XWB %s: ' % wb.bank_file + '; '.join(diffs[:6]) + (' (+%d more)' % (len(diffs) - 6)
                                                                     if len(diffs) > 6 else ''))
        else:
            agree += 1
    say('xwb cross-check: %d of %d project wave banks agree with the shipped .xwb in name, entry count and, '
        'entry by entry, channels, rate and length (within 1%%)' % (agree, len(wavebanks)))

    if args.no_encode:
        with open(os.path.join(out_sounds, 'cook-report.txt'), 'w', newline='\n') as f:
            f.write('\n'.join(report) + '\n')
        return 0

    # --- encode ---------------------------------------------------------------------------------------------
    cook_wbs = [wb for wb in wavebanks if wb.name in needed]
    jobs = {}
    for wb in cook_wbs:
        q = args.music_quality if wb.music else args.quality
        for e in wb.entries:
            if e.source:
                jobs[(e.source, q)] = None
    print('encoding %d distinct sources with %d encoders...' % (len(jobs), args.jobs))
    fresh = 0
    failures = []
    sounds = cookprogress.Count('sound', len(jobs))

    def label(path):
        return cookprogress.rel(path, cache if os.path.abspath(path).startswith(os.path.abspath(cache)) else args.src)

    def encode_one(job):
        sounds.start(label(job[0]))
        return cached_encode(job)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(encode_one, (src, cache, q)): (src, q) for (src, q) in jobs}
        for fut in concurrent.futures.as_completed(futs):
            src, dst, err, hit = fut.result()
            jobs[futs[fut]] = dst
            fresh += 0 if hit else 1
            if err:
                failures.append((src, err))
            sounds.end(label(src), note='FAILED' if err else 'from the cache' if hit else 'encoded')
    sounds.done()
    say('encoded: %d sources (%d now, %d from the cache), %d failures' % (len(jobs), fresh, len(jobs) - fresh,
                                                                         len(failures)))
    for src, err in failures:
        say('ENCODE FAILED %s: %s' % (os.path.relpath(src, args.src), err))

    # --- pack + write ---------------------------------------------------------------------------------------
    music_rel = {}
    total_sound_bytes = total_music_bytes = 0
    banks = cookprogress.Count('wave bank', len(cook_wbs))
    for wb in cook_wbs:
        banks.start('Sounds/%s' % wb.bank_file)
        q = args.music_quality if wb.music else args.quality
        for e in wb.entries:
            if e.source and not jobs.get((e.source, q)):
                e.missing = 'encode-failed'
        if wb.music:
            ent = [e for e in wb.entries if not e.missing]
            for e in ent:
                track = e.track
                dst = os.path.join(out_music, track + '.ogg')
                shutil.copyfile(jobs[(e.source, q)], dst)
                e.offset, e.size = 0, os.path.getsize(dst)
                e.data = '../Music/%s.ogg' % track
                music_rel[wb.name] = e.data
                total_music_bytes += e.size
            write_wavebank(wb, out_sounds, music_rel)
            continue
        ogp = os.path.join(out_sounds, wb.stem + '.ogp')
        with open(ogp + '.part', 'wb') as f:
            for e in wb.entries:
                if e.missing:
                    continue
                with open(jobs[(e.source, q)], 'rb') as g:
                    blob = g.read()
                e.offset, e.size = f.tell(), len(blob)
                f.write(blob)
        os.replace(ogp + '.part', ogp)
        total_sound_bytes += os.path.getsize(ogp)
        write_wavebank(wb, out_sounds, music_rel)

    # Music tracks that no wave bank names (Music/*.wav has 23, the project 21) are cooked too.
    music_src = os.path.join(args.src, 'Music')
    for fn in sorted(os.listdir(music_src) if os.path.isdir(music_src) else []):
        if not fn.lower().endswith('.wav'):
            continue
        dst = os.path.join(out_music, os.path.splitext(fn)[0] + '.ogg')
        if os.path.exists(dst):
            continue
        src, enc, err, _ = cached_encode((os.path.join(args.src, 'Music', fn), cache, args.music_quality))
        if err:
            say('ENCODE FAILED Music/%s: %s' % (fn, err))
            continue
        shutil.copyfile(enc, dst)
        total_music_bytes += os.path.getsize(dst)
        say('MUSIC %s: not used by any wave bank of the project; cooked anyway' % fn)

    banks.done()
    cue_tables = cookprogress.Count('cue table', len(soundbanks))
    for sb in soundbanks:
        cue_tables.start('Sounds/%s' % sb.bank_file)
        write_cues(sb, out_sounds, base_by_name, groups)
    cue_tables.done()

    xbox = sum(os.path.getsize(os.path.join(sounds_dir, f)) for f in os.listdir(sounds_dir)
               if f.lower().endswith(('.xwb', '.xsb')))
    say('cooked: %d wave banks (%.1f MB of sound packs), %d music tracks (%.1f MB), %d cue tables; '
        'Xbox banks (.xwb+.xsb): %.1f MB' % (len(cook_wbs), total_sound_bytes / 1e6,
                                              len([f for f in os.listdir(out_music) if f.endswith('.ogg')]),
                                              total_music_bytes / 1e6, len(soundbanks), xbox / 1e6))
    with open(os.path.join(out_sounds, 'cook-report.txt'), 'w', newline='\n') as f:
        f.write('\n'.join(report) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
