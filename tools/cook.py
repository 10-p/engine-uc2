#!/usr/bin/env python3
"""cook.py: cook the game folder the engine runs from, out of the game's Xbox disc or Epic's source tree.

  cook.py --in <UC2.iso | disc folder | uc2-avaris-2226> --out <dir> [--xbox-audio] [--skip audio,movies]
          [--uc2-binary-path <uc2.bin | uc2.exe>] [--ucc-binary-path <ucc-bin | ucc.exe>]
  cook.py --check [--in <...>]       a dry run of the tools (and the input's checks), nothing written
  cook.py --ask [--in <...>]         checks the tools, then asks for the input and the game folder not given
  cook.cmd [<options> | <disc image>]  Windows: runs cook.py with Python 3.8+ from PATH, with the options, or with
                                     --ask (and the disc image dropped on it)

Inputs (recognised by themselves; --source xbox|epic when one is not)
  a disc image   the game's Xbox disc as an .iso: an xiso or a full dump (read by xiso.py)
  a disc folder  the disc's files: System/ (the 17 shipped .u, the final inis and localisation), Sounds/ (the XACT
                 banks and Avaris.xap), Movies/ and Textures/Movies/, and the Xbox-format packages (XboxMaps/*.LIN
                 linear loads, XboxTextures/, XboxStaticMeshes/, XboxAnimations/ with the texture and vertex data in
                 .xpr bundles), which cook-xbox-packages.py converts to the PC format, in the tables of the PC game
                 folder's packages (uc2-pc-tables.json.gz): a server on them and a client on the PC folder play
                 together. --pc-packages <dir> takes PC-format packages from a folder instead.
  Epic's tree    uc2-avaris-2226: the PC-format packages (Maps/, Textures/, StaticMeshes/, Animations/), System/, the
                 XACT project with its WAVs (Sounds/Avaris.xap, SoundData/, Music/) and the XMV movies.
  an archive disc  a disc folder whose packages are in a module archive, System/*.umd (or a gzip of one, the preview
                 build's XboxGame.gz; xumd.py), and in linear-load streams, System/*.lin (xlin.py): Unreal
                 Championship. The archive's members are copied as they are
                 into the folders their archive paths name; the packages only the streams hold (the maps, the
                 maps' static mesh packages) are rebuilt from them in their own format (cook-lin-packages.py).
                 Beside them: the localisation, Build.ini, the disc's Default.ini and DefUser.ini (as DefaultXbox.ini
                 and DefUserXbox.ini), the Karma data (*.ka), the boot pictures (*.tga), the XACT banks
                 (Sounds/*.xsb, *.xwb) and the movies (*.wmv) at the disc's root.
  add-ons        further --in folders, after the first: downloadable content packs (a folder holding them is
                 searched); without them, an archive disc folder's own DLC/ folder, when it has one. Their streams are rebuilt with the disc's, their packages go to the folders their kind
                 names, their localisation into System/ (a file the disc has too is merged, key by key); copies of
                 one pack (one per region) count once.

Standalone: Python 3.8 or newer, the scripts beside this one, and ffmpeg with ffprobe for the audio and the movies.
Nothing is kept between runs: a disc image is extracted into <out>/.cook-work, where the steps also work, and that
folder is removed at the end; every sound and movie is encoded again.

Steps
  1. tools: Python and the modules the cook uses, the scripts beside this one, the PC tables, ffmpeg and ffprobe:
     each encoder tried on a generated sound or picture, each decoder and demuxer looked up (and, with
     --uc2-binary-path, the libraries the game loads). What is missing is listed with how to install it and what the cook does without it.
  2. input: recognised and its layout checked; a disc image extracted; ffmpeg tried on the input's smallest movie.
  3. System/ and the packages: copied (a reflink where the file system can), each package checked to be PC format;
     from a disc, converted by cook-xbox-packages.py (report: Maps/xbox-packages.txt); from an archive disc, the
     archive expanded and the streams' packages rebuilt by cook-lin-packages.py (same report).
  4. audio (cook-audio.py): Sounds/*.uc2wb, *.ogp, *.uc2cues, Music/*.ogg (Ogg Vorbis), from the project's WAVs or
     decoded from the disc's banks. --xbox-audio copies the disc's .xsb/.xwb instead, which the engine plays itself.
  5. movies (cook-movies.py): Movies/*.ogv, *.oga and Textures/Movies/*.ogv (Ogg Theora/Vorbis).
  6. binaries, when asked: --uc2-binary-path copies the game into System/ with the files it runs with (from a release
     folder the inis and the OpenAL library beside it; from a CMake build that build's OpenAL library and patched
     script packages and the repository's inis), --ucc-binary-path copies UCC. The cook itself runs neither.
  7. COOK.txt (what was cooked from what) and MANIFEST.sha256.

The output folder is created, or must be one cook.py made (it keeps the list of its files in .cook-files): a re-cook
replaces its files and removes the ones it no longer writes, and leaves everything else (the engine's Avaris.ini,
User.ini, logs, Save/) alone. Each step's full log is in <out>/.cook-logs/. The console shows each stage ('stage 3 of
7: ...', and its time) and every file the stages work on, numbered ('processing package 12 of 180: ...'; cookprogress.py).

  --skip audio,movies   leave those steps out (an earlier cook's files stay)
  --jobs N              how many packages, sounds and movies are converted at once, each on one processor
                        (default: half the CPUs)
"""

import argparse
import datetime
import errno
import hashlib
import importlib
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time

try:
    import fcntl        # reflink copies (Linux)
except ImportError:
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

try:
    import cookprogress
except ImportError:
    sys.exit('cook.py: cookprogress.py is not beside it: unpack every file of the tool\'s archive into one folder')

PACKAGE_TAG = 0x9E2A83C1
SCRIPT_PACKAGES = ('Core', 'Engine', 'UCAnnouncements', 'Editor', 'UnrealEd', 'IpDrv', 'UWeb', 'GamePlay', 'UnrealGame',
                   'UCElements', 'UCGameplay', 'UCEffects', 'UCCharacters', 'UCInventory', 'UCMutators', 'GUI', 'UCMenu')
# The folders of PC-format packages: (folder, extension).
PACKAGE_DIRS = (('Maps', '.unr'), ('Maps/ComboMatinees', '.unr'), ('Textures', '.utx'), ('StaticMeshes', '.usx'),
                ('Animations', '.ukx'))
# What the engine needs from the disc (an image is extracted only that far).
DISC_DIRS = ('System', 'Sounds', 'Movies', 'Textures', 'XboxMaps', 'XboxTextures', 'XboxStaticMeshes',
             'XboxAnimations')
# The input's top folders the cook reads, Epic's tree's and the disc's.
READ_DIRS = {d.lower() for d in DISC_DIRS + ('Maps', 'StaticMeshes', 'Animations', 'SoundData', 'Music')}
FICLONE = 0x40049409
TABLES = 'uc2-pc-tables.json.gz'
# The scripts the cook runs and imports, beside this one.
SCRIPTS = ('cook-xbox-packages.py', 'cook-audio.py', 'cook-movies.py', 'cookprogress.py', 'xiso.py', 'uc2xpkg.py',
           'uc2xpr.py',
           'uc2xbsp.py', 'uc2xtex.py', 'uc2xmesh.py', 'uc2xrawtri.py', 'uc2xorder.py', 'uc2xstrip.py', 'uc2xmat.py',
           'uc2xskel.py', 'uc2xterrain.py', 'uc2xtables.py', 'uc2xrefs.py', 'uc2types.py', 'scripts/ucpkg.py',
           'uc2xwb.py', 'uc2xsb.py', 'xumd.py', 'xlin.py', 'ue2fmt.py', 'ue2lin.py', 'uc1terrain.py',
           'uc1precache.py', 'cook-lin-packages.py')
# Standard modules the cook's scripts import that a Python build can lack.
MODULES = ('zlib', 'gzip', 'json', 'hashlib', 'concurrent.futures', 'multiprocessing', 'difflib', 'array')

# ffmpeg features per step: (kind, name, why).
FFMPEG_NEEDS = {
    'audio': [('encoder', 'libvorbis', 'Ogg Vorbis sound and music'), ('demuxer', 'wav', 'the WAV sources')],
    'audio-xbox': [('decoder', 'wmav2', 'the WMA music track of the disc'), ('demuxer', 'asf', 'the WMA music track')],
    'movies': [('demuxer', 'xmv', 'the Xbox movies'), ('decoder', 'wmv2', 'XMV video'),
               ('decoder', 'adpcm_ima_xbox', 'XMV audio'), ('encoder', 'libtheora', 'Ogg Theora video'),
               ('encoder', 'libvorbis', 'Ogg Vorbis movie audio')],
    'movies-asf': [('demuxer', 'asf', 'the WMV movies'), ('decoder', 'wmv1', 'WMV video'),
                   ('decoder', 'wmav2', 'WMV audio'), ('encoder', 'libtheora', 'Ogg Theora video'),
                   ('encoder', 'libvorbis', 'Ogg Vorbis movie audio')],
}
# The encoders tried on a generated input: (encoder, lavfi source, ffmpeg options, what ffprobe must read back).
FFMPEG_TRIES = {
    'libvorbis': ('anullsrc=r=44100:cl=stereo', ['-t', '0.2', '-c:a', 'libvorbis', '-q:a', '4'], 'vorbis'),
    'libtheora': ('testsrc=size=64x64:rate=10', ['-t', '0.3', '-c:v', 'libtheora', '-q:v', '7'], 'theora'),
}
# Libraries uc2.bin loads, and the packages that provide them: (soname, debian/ubuntu, fedora, arch).
GAME_LIBS = (
    ('libX11.so.6', 'libx11-6', 'libX11', 'libx11'),
    ('libXext.so.6', 'libxext6', 'libXext', 'libxext'),
    ('libXcursor.so.1', 'libxcursor1', 'libXcursor', 'libxcursor'),
    ('libXi.so.6', 'libxi6', 'libXi', 'libxi'),
    ('libXfixes.so.3', 'libxfixes3', 'libXfixes', 'libxfixes'),
    ('libXrandr.so.2', 'libxrandr2', 'libXrandr', 'libxrandr'),
    ('libXss.so.1', 'libxss1', 'libXScrnSaver', 'libxss'),
    ('libGL.so.1', 'libgl1', 'mesa-libGL', 'libglvnd'),
)
# Space the cooked folder takes, in bytes (the extracted disc image comes on top while the cook runs).
OUT_SIZE = 2200 << 20
# An archive disc: the folder of each package kind, for a module archive's members (their archive path says it too)
# and an add-on's loose packages.
PACKAGE_FOLDERS = {'.u': 'System', '.utx': 'Textures', '.usx': 'StaticMeshes', '.ukx': 'Animations',
                   '.uax': 'Sounds', '.ut2': 'Maps', '.unr': 'Maps'}
# Epic's localisation extensions (international, German, Spanish, French, Italian), copied into System/.
LOCALIZATION = ('.int', '.det', '.est', '.frt', '.itt')
# The disc's inis the game folder keeps under Epic's Xbox names; the engine's PC inis come with the binaries.
XBOX_INIS = (('Default.ini', 'DefaultXbox.ini'), ('DefUser.ini', 'DefUserXbox.ini'), ('Build.ini', 'Build.ini'))
# An archive disc's root files: (extension, folder in the game folder, what they are).
ROOT_FILES = (('.ka', 'KarmaData', 'Karma data'), ('.tga', 'Help', 'boot pictures'))


class CookError(Exception):
    pass


def say(msg=''):
    print(msg, flush=True)


class Stages:
    """The cook's stages, each announced as 'stage N of 7: <title>' and closed with its time."""

    TITLES = ('tools', 'input', 'System/ and the packages', 'audio', 'movies', 'binaries',
              'COOK.txt, MANIFEST.sha256')

    def __init__(self):
        self.n = 0
        self.since = None
        self.t0 = time.time()

    def start(self, n, note=''):
        self.end()
        self.n, self.since = n, time.time()
        say('stage %d of %d: %s%s' % (n, len(self.TITLES), self.TITLES[n - 1], note))

    def end(self):
        if self.since is not None:
            say('  stage %d of %d done in %s' % (self.n, len(self.TITLES), cookprogress.duration(time.time() -
                                                                                               self.since)))
            self.since = None

    def total(self):
        return cookprogress.duration(time.time() - self.t0)


STAGES = Stages()


def access_tips():
    """What usually helps when the system refuses the cook a file."""
    if distro() == 'windows':
        return ['the game folder has to be one you can write to: not under C:\\Program Files or C:\\Windows '
                '(a folder such as C:\\Games\\UC2 works)',
                'close the game, UnrealEd and any Explorer window showing the folder: Windows does not let a program '
                'replace a file another one has open',
                'Windows Security\'s Controlled folder access keeps programs out of Documents, Pictures and the '
                'Desktop: choose another folder, or allow python.exe (Windows Security > Virus & threat protection > '
                'Ransomware protection)',
                'an antivirus can hold a file it is scanning: run the cook again']
    return ['the game folder has to be one you can write to (its owner and permissions)',
            'a file the cook replaces must not be read-only']


def os_error_help(ex):
    """An OSError as the system reported it, the file it was about, and what usually helps."""
    msg = str(ex.strerror or ex)
    if ex.filename2:
        msg += ': %s -> %s' % (ex.filename, ex.filename2)
    elif ex.filename:
        msg += ': %s' % ex.filename
    win = getattr(ex, 'winerror', None)
    in_use = ('another program has %s open: close the game, UnrealEd and any Explorer window showing the folder, '
              'then run the cook again' % (ex.filename2 or 'the file'))
    if win in (32, 33):
        tips = [in_use]
    elif isinstance(ex, PermissionError) and ex.filename2 and os.path.exists(ex.filename2):
        # Windows refuses to replace a file another program has open, and says only "Access is denied".
        tips = [in_use] + access_tips()[2:]
    elif isinstance(ex, PermissionError):
        tips = access_tips()
    elif ex.errno == errno.ENOSPC or win in (39, 112):
        tips = ['the disk is full: the game folder takes about 2.3 GB, and a disc image as much again while the cook '
                'runs']
    elif ex.errno == errno.ENAMETOOLONG or win == 206 or (win == 3 and len(str(ex.filename or '')) > 240):
        tips = ['the path is too long for Windows: use a short folder such as C:\\UC2']
    else:
        tips = []
    return msg + ''.join('\n  - ' + t for t in tips)


def replace(src, dst):
    """os.replace, tried again for two seconds while Windows refuses it (an antivirus scanning the new file)."""
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4 or distro() != 'windows':
                raise
            time.sleep(0.5)


# ------------------------------------------------------------------------------------------------------------
# Tools
# ------------------------------------------------------------------------------------------------------------

def distro():
    """'debian', 'fedora', 'arch', 'suse', 'macos', 'windows' or ''."""
    if sys.platform == 'darwin':
        return 'macos'
    if sys.platform.startswith(('win', 'cygwin', 'msys')):
        return 'windows'
    try:
        text = open('/etc/os-release').read().lower()
    except OSError:
        return ''
    ids = ' '.join(l.split('=', 1)[1].strip('"') for l in text.splitlines() if l.startswith(('id=', 'id_like=')))
    for name, keys in (('debian', ('debian', 'ubuntu')), ('fedora', ('fedora', 'rhel')), ('arch', ('arch',)),
                       ('suse', ('suse',))):
        if any(k in ids.split() for k in keys):
            return name
    return ''


def install_hint(debian=(), fedora=(), arch=(), suse=(), macos=(), windows=''):
    d = distro()
    if d == 'windows':
        return windows or 'see the tool\'s website'
    cmd = {'debian': ('sudo apt install', debian), 'fedora': ('sudo dnf install', fedora),
           'arch': ('sudo pacman -S', arch), 'suse': ('sudo zypper install', suse),
           'macos': ('brew install', macos)}.get(d)
    if cmd and cmd[1]:
        return '%s %s' % (cmd[0], ' '.join(cmd[1]))
    return 'Debian/Ubuntu: sudo apt install %s; Fedora: sudo dnf install %s; Arch: sudo pacman -S %s' % (
        ' '.join(debian), ' '.join(fedora), ' '.join(arch))


def ffmpeg_hint():
    return install_hint(['ffmpeg'], ['ffmpeg (RPM Fusion)'], ['ffmpeg'], ['ffmpeg-7 (Packman)'], ['ffmpeg'],
                        'winget install Gyan.FFmpeg, or an ffmpeg build from https://ffmpeg.org/download.html with '
                        'ffmpeg.exe and ffprobe.exe on PATH; then open a new window')


def ffmpeg_features(kind):
    flag = {'encoder': '-encoders', 'decoder': '-decoders', 'demuxer': '-demuxers'}[kind]
    r = subprocess.run(['ffmpeg', '-hide_banner', flag], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    names = set()
    for line in r.stdout.decode('latin-1').splitlines():
        parts = line.split()
        # " V....D libtheora  ..." (codecs) or " D  xmv  ..." / " DE asf ..." (formats, comma lists allowed)
        if len(parts) >= 2 and parts[0] != '--' and not parts[0].endswith('='):
            for n in parts[1].split(','):
                names.add(n)
    return names


def ffmpeg_try(encoder, tmp):
    """Encodes a generated input with encoder and reads it back with ffprobe: None, or what went wrong."""
    source, opts, codec = FFMPEG_TRIES[encoder]
    out = os.path.join(tmp, encoder + '.ogg')
    r = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', source] + opts +
                       ['-f', 'ogg', out], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode or not os.path.isfile(out) or not os.path.getsize(out):
        err = (r.stdout.decode('latin-1').strip().splitlines() or ['?'])[-1]
        if 'lavfi' in err:
            return None         # an ffmpeg without the generated sources: its encoder list has to do
        return 'ffmpeg could not encode with it: %s' % err
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', out],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    got = r.stdout.decode('latin-1').split()
    if r.returncode or codec not in got:
        return 'ffprobe read %s back, not %s' % (' '.join(got) or 'nothing', codec)
    return None


def ffmpeg_steps(args):
    steps = []
    if 'audio' not in args.skip and not args.xbox_audio:
        steps.append('audio')
        if args.source not in ('epic', 'umd'):
            steps.append('audio-xbox')
    if 'movies' not in args.skip:
        steps.append('movies-asf' if args.source == 'umd' else 'movies')
    return steps


def check_tools(args):
    """A dry run of what the cook runs. Returns the problems: (what is missing, what for, how to get it)."""
    problems = []
    if sys.version_info < (3, 8):
        problems.append(('Python 3.8 or newer (this is %s)' % platform.python_version(), 'every step',
                         install_hint(['python3'], ['python3'], ['python'], ['python3'], ['python'],
                                      'https://www.python.org/downloads/ (tick "Add python.exe to PATH")')))
    for m in MODULES:
        try:
            importlib.import_module(m)
        except ImportError:
            problems.append(('the Python module %s' % m, 'the package conversion',
                             'a Python build with it (the python.org builds and the distributions\' have it)'))
    lacking = [s for s in SCRIPTS if not os.path.isfile(os.path.join(HERE, *s.split('/')))]
    if lacking:
        problems.append(('%s beside cook.py' % ', '.join(lacking), 'the cook',
                         'the whole tool: unpack every file of its archive into one folder'))
    for s in SCRIPTS:
        p = os.path.join(HERE, *s.split('/'))
        if s not in lacking:
            try:
                with open(p, 'rb') as f:
                    compile(f.read(), p, 'exec')
            except (SyntaxError, ValueError) as ex:
                problems.append(('a readable %s (%s)' % (s, ex), 'the cook', 'the tool\'s archive unpacked again'))
    if args.source not in ('epic', 'umd') and not args.pc_packages and not args.disc_tables:
        tables = os.path.join(HERE, TABLES)
        try:
            import uc2xtables
            if not uc2xtables.load(tables):
                raise ValueError('no packages')
        except (OSError, ValueError, EOFError) as ex:
            why = ex.strerror if isinstance(ex, OSError) and ex.strerror else str(ex)
            problems.append(('%s beside cook.py (%s)' % (TABLES, why), 'the disc\'s packages, written in the PC '
                             'packages\' tables so that they play online with the PC game folder',
                             'the tool\'s archive or the repository, which have it (tools/dev/make-pc-tables.py '
                             'writes it)'))
    steps = ffmpeg_steps(args)
    if steps:
        missing = [t for t in ('ffmpeg', 'ffprobe') if not shutil.which(t)]
        for t in missing:
            problems.append((t, 'the audio and movie steps (the packages need no ffmpeg: --skip audio,movies '
                             'leaves those steps out, --xbox-audio copies the disc\'s sound banks instead)',
                             ffmpeg_hint()))
        if not missing:
            have = {k: ffmpeg_features(k) for k in ('encoder', 'decoder', 'demuxer')}
            tried = {}
            with tempfile.TemporaryDirectory(prefix='uc2-cook-check-') as tmp:
                for step in steps:
                    for kind, name, why in FFMPEG_NEEDS[step]:
                        if kind == 'encoder' and name in FFMPEG_TRIES and name in have[kind]:
                            if name not in tried:
                                tried[name] = ffmpeg_try(name, tmp)
                            err = tried[name]
                        else:
                            err = None if name in have[kind] else 'not in this ffmpeg'
                        if err:
                            problems.append(('ffmpeg %s %s: %s' % (kind, name, err), why,
                                             'an ffmpeg built with it: ' + ffmpeg_hint()))
    if args.uc2_binary_path and not args.uc2_binary_path.lower().endswith('.exe'):
        game = args.uc2_binary_path
        if os.path.isfile(game) and shutil.which('ldd'):
            r = subprocess.run(['ldd', game], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            out = r.stdout.decode('latin-1')
            libs = [l for l in GAME_LIBS if '%s => not found' % l[0] in out]
            import ctypes.util
            if not ctypes.util.find_library('GL'):
                libs += [l for l in GAME_LIBS if l[0] == 'libGL.so.1']
            for soname, deb, fed, arc in libs:
                problems.append((soname, 'the game (uc2.bin)', install_hint([deb], [fed], [arc])))
    return problems


def output_problem(path):
    """Why the cook cannot make its game folder at path (tried: the folder made and a file written), or None."""
    p = os.path.abspath(path)
    if os.path.isdir(p) and os.listdir(p) and not os.path.isfile(os.path.join(p, '.cook-files')):
        return '%s holds other files: give a new or empty folder, or one the cook made before' % p
    try:
        os.makedirs(p, exist_ok=True)
        test = os.path.join(p, '.cook-write-test')
        with open(test, 'w') as f:
            f.write('cook')
        os.remove(test)
    except OSError as ex:
        return os_error_help(ex)
    return None


def ask(args):
    """--ask (cook.cmd without arguments, or with a disc image dropped on it): asks for what the command line did
    not give, the disc image and the game folder. False: the player quit."""
    while not args.input:
        say()
        p = input('Drag the disc image (.iso) or the disc\'s folder into this window and press Enter '
                  '(Enter alone quits): ').strip().strip('"')
        if not p:
            return False
        if os.path.exists(p):
            args.input = p
        else:
            say('  there is no file or folder %s' % p)
    default = os.path.join(os.path.dirname(HERE), 'UC2')
    while not args.out and not args.check:
        say()
        p = input('The game folder to make (Enter: %s): ' % default).strip().strip('"') or default
        err = output_problem(p)
        if err:
            say('  ' + err)
        else:
            args.out = p
    say()
    return True


# ------------------------------------------------------------------------------------------------------------
# Input
# ------------------------------------------------------------------------------------------------------------

def find_ci(root, rel):
    """The path of rel below root, matched case-insensitively (disc folders are upper case on some dumps)."""
    cur = root
    for part in rel.split('/'):
        if os.path.exists(os.path.join(cur, part)):
            cur = os.path.join(cur, part)
            continue
        try:
            match = [e for e in os.listdir(cur) if e.lower() == part.lower()]
        except OSError:
            return None
        if not match:
            return None
        cur = os.path.join(cur, match[0])
    return cur


def files_in(root, rel, ext):
    d = find_ci(root, rel)
    if not d or not os.path.isdir(d):
        return []
    return sorted(os.path.join(d, f) for f in os.listdir(d)
                  if f.lower().endswith(ext) and os.path.isfile(os.path.join(d, f)))


class Listing:
    """The input's files, '/'-separated paths below its root with their sizes: of a folder or of a disc image."""

    def __init__(self, files):
        self.files = {p.lower(): (p, size) for p, size in files}
        self.dirs = set()
        for low in self.files:
            parts = low.split('/')
            for k in range(1, len(parts)):
                self.dirs.add('/'.join(parts[:k]))

    @classmethod
    def of_folder(cls, root):
        """The files of the folders the cook reads (Epic's tree has its sources beside them)."""
        out = []
        for top in sorted(os.listdir(root)):
            p = os.path.join(root, top)
            if os.path.isfile(p):
                out.append((top, os.path.getsize(p)))
            elif top.lower() in READ_DIRS:
                for dirpath, _, files in os.walk(p):
                    for fn in files:
                        f = os.path.join(dirpath, fn)
                        out.append((os.path.relpath(f, root).replace(os.sep, '/'), os.path.getsize(f)))
        return cls(out)

    def size(self, rel_dirs):
        """The bytes of the files below these folders."""
        pre = tuple(d.lower() + '/' for d in rel_dirs)
        return sum(size for low, (_, size) in self.files.items() if low.startswith(pre))

    def has(self, rel):
        return rel.lower() in self.files or rel.lower() in self.dirs

    def find(self, rel_dir, ext):
        """(path, size) of the files of rel_dir (not below it; '' is the root) ending in ext."""
        pre = rel_dir.lower().rstrip('/') + '/' if rel_dir else ''
        return sorted(v for low, v in self.files.items()
                      if low.startswith(pre) and '/' not in low[len(pre):] and low.endswith(ext))


def looks_like(listing):
    """'epic', 'xbox', 'umd' or None, from the folders only Epic's tree or only a disc has."""
    if listing.has('SoundData') or listing.find('Maps', '.unr'):
        return 'epic'
    if listing.find('System', '.umd') or listing.find('System', '.gz') and listing.find('System', '.lin'):
        return 'umd'
    if listing.find('XboxMaps', '.lin') or listing.has('default.xbe') or not listing.has('Maps'):
        return 'xbox' if listing.has('System') else None
    return None


def open_input(args):
    """The input's listing, and the image when it is a disc image."""
    path = os.path.abspath(args.input)
    if os.path.isdir(path):
        return Listing.of_folder(path), None
    if not os.path.isfile(path):
        raise CookError('--in %s: no such folder or file' % args.input)
    import xiso
    try:
        img = xiso.Image(path)
        return Listing((p, size) for p, size, _ in img.walk()), img
    except (xiso.XisoError, OSError) as ex:
        raise CookError('--in %s: not a disc image the cook reads (%s)' % (args.input, ex))


def disc_parts(args, listing):
    """The folders and root files of a disc the cook reads."""
    if args.source != 'umd':
        return DISC_DIRS
    roots = [p for low, (p, _) in listing.files.items() if '/' not in low and low.endswith(
        tuple(ext for ext, _, _ in ROOT_FILES) + ('.wmv', '.asf'))]
    return ('System', 'Sounds', 'Media') + tuple(roots)


def extract(args, img, work, listing):
    """A disc image's files the cook reads, into work/disc."""
    import xiso
    dest = os.path.join(work, 'disc')
    parts = disc_parts(args, listing)
    say('  extracting %s of the image into %s' % (', '.join(parts), dest))

    def progress(path, length, number, count):
        say('    extracting file %d of %d: %s (%.1f MB)' % (number, count, path, length / 1e6))
    try:
        n, total = img.extract(dest, parts, progress)
    except xiso.XisoError as ex:
        raise CookError(str(ex))
    if n == 0:
        raise CookError('%s: the image has none of %s' % (args.input, ', '.join(DISC_DIRS)))
    say('  %d files, %.1f MB' % (n, total / 1e6))
    return dest


def check_input(args, listing):
    """Returns the list of problems with the input's layout for args.source."""
    problems = []
    if args.source == 'umd':
        return check_archive_disc(args, listing)
    have = {os.path.splitext(os.path.basename(p))[0].lower() for p, _ in listing.find('System', '.u')}
    lacking = [p for p in SCRIPT_PACKAGES if p.lower() not in have]
    if lacking:
        problems.append('System/ lacks the script packages %s' % ', '.join(lacking))
    if 'audio' not in args.skip:
        if args.xbox_audio:
            if not listing.find('Sounds', '.xsb'):
                problems.append('Sounds/ has no .xsb/.xwb banks (--xbox-audio)')
        elif not listing.has('Sounds/Avaris.xap'):
            problems.append('no Sounds/Avaris.xap (the XACT project the audio cook reads; --xbox-audio copies the '
                            'banks instead)')
        elif args.source == 'epic' and not listing.has('SoundData'):
            say('  note: no SoundData/: every wave is decoded from the shipped .xwb')
    if 'movies' not in args.skip and not listing.find('Movies', '.xmv'):
        problems.append('no Movies/*.xmv')
    if args.source == 'xbox' and not args.pc_packages:
        for rel, ext in (('XboxMaps', '.lin'), ('XboxTextures', '.xpr'), ('XboxTextures', '.utx'),
                         ('XboxStaticMeshes', '.usx'), ('XboxAnimations', '.ukx')):
            if not listing.find(rel, ext):
                problems.append('no %s/*%s (the Xbox-format packages to convert; --pc-packages takes PC ones '
                                'instead)' % (rel, ext))
        if not listing.has('System/Script.lin'):
            problems.append('no System/Script.lin (the entry level)')
    elif args.source == 'epic':
        for rel, ext in PACKAGE_DIRS[:1] + PACKAGE_DIRS[2:]:
            if not listing.find(rel, ext):
                problems.append('no %s/*%s' % (rel, ext))
    elif args.pc_packages:
        for rel, ext in PACKAGE_DIRS[:1] + PACKAGE_DIRS[2:]:
            if not files_in(args.pc_packages, rel, ext):
                problems.append('%s: no %s/*%s' % (args.pc_packages, rel, ext))
    return problems


def check_archive_disc(args, listing):
    """The problems with an archive disc's layout (and its add-ons')."""
    problems = []
    if not listing.find('System', '.lin'):
        problems.append('no System/*.lin (the levels\' linear-load streams)')
    if not listing.has('System/Build.ini'):
        problems.append('no System/Build.ini')
    if 'audio' not in args.skip and not listing.find('Sounds', '.xsb'):
        problems.append('no Sounds/*.xsb (the XACT sound bank)')
    if 'movies' not in args.skip and not listing.find('', '.wmv'):
        problems.append('no *.wmv movies at the disc\'s root')
    for path in args.addons:
        if not os.path.isdir(path):
            problems.append('--in %s: an add-on is a folder' % path)
        elif not addon_files(path):
            problems.append('--in %s: no streams (.lin), packages or localisation in it' % path)
    return problems


def try_movie(args, listing, img):
    """ffmpeg on the first second of the input's smallest movie: None, or what went wrong."""
    if 'movies' not in args.skip and shutil.which('ffmpeg'):
        movies = listing.find('Movies', '.xmv') + listing.find('', '.wmv')
        if movies:
            rel, size = min(movies, key=lambda m: m[1])
            with tempfile.TemporaryDirectory(prefix='uc2-cook-check-') as tmp:
                if img is not None:
                    img.extract(tmp, [rel])
                    path = find_ci(tmp, rel)
                else:
                    path = find_ci(os.path.abspath(args.input), rel)
                r = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', path, '-t', '1', '-f',
                                    'null', '-'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if r.returncode:
                    return '%s: %s' % (rel, (r.stdout.decode('latin-1').strip().splitlines() or ['?'])[-1])
    return None


def check_space(args, listing, img):
    """The free space where the output goes, against what the steps write there."""
    need = OUT_SIZE + (listing.size(DISC_DIRS) if img is not None else 0)
    d = os.path.abspath(args.out)
    while not os.path.isdir(d):
        d = os.path.dirname(d)
    free = shutil.disk_usage(d).free
    if free < need:
        return '%s has %.1f GB free; the cook writes about %.1f GB there%s' % (
            d, free / 1e9, need / 1e9, ' (the extracted disc image is removed at the end)' if img else '')
    return None


def package_licensee(path):
    with open(path, 'rb') as f:
        head = f.read(8)
    if len(head) < 8:
        return None
    tag, ver, lic = struct.unpack('<IHH', head)
    return lic if tag == PACKAGE_TAG else None


# ------------------------------------------------------------------------------------------------------------
# Output
# ------------------------------------------------------------------------------------------------------------

class Output:
    """The output folder and the files the cook writes in it."""

    def __init__(self, path):
        self.path = path
        self.list_path = os.path.join(path, '.cook-files')
        self.work = os.path.join(path, '.cook-work')
        self.logs = os.path.join(path, '.cook-logs')
        self.old = set()
        self.new = set()

    def open(self):
        if os.path.isdir(self.path) and os.listdir(self.path) and not os.path.isfile(self.list_path):
            raise CookError('%s exists and was not made by cook.py (no .cook-files): give an empty or new folder'
                            % self.path)
        os.makedirs(self.path, exist_ok=True)
        if os.path.isfile(self.list_path):
            self.old = {l.rstrip('\n') for l in open(self.list_path) if l.strip()}
        shutil.rmtree(self.work, ignore_errors=True)
        shutil.rmtree(self.logs, ignore_errors=True)
        os.makedirs(self.work)
        os.makedirs(self.logs)

    def close(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def abs(self, rel):
        return os.path.join(self.path, *rel.split('/'))

    def log(self, step):
        return os.path.join(self.logs, step + '.log')

    def copy(self, src, rel):
        """rel becomes a copy of src (a reflink where the file system can) unless it already is one (size, mtime)."""
        dst = self.abs(rel)
        self.new.add(rel)
        st = os.stat(src)
        try:
            dt = os.stat(dst)
            if dt.st_size == st.st_size and int(dt.st_mtime) == int(st.st_mtime):
                return False
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + '.part'
        with open(src, 'rb') as f, open(tmp, 'wb') as g:
            try:
                if fcntl is None:
                    raise OSError
                fcntl.ioctl(g.fileno(), FICLONE, f.fileno())
            except OSError:
                shutil.copyfileobj(f, g, 1 << 22)
        os.utime(tmp, (st.st_atime, st.st_mtime))
        os.chmod(tmp, 0o755 if st.st_mode & 0o111 else 0o644)
        replace(tmp, dst)
        return True

    def move(self, src, rel):
        """rel becomes src, moved (src is in the work folder, on the same file system)."""
        dst = self.abs(rel)
        self.new.add(rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        replace(src, dst)

    def adopt(self, rel_dir):
        """Counts every file below rel_dir (written by a step's own tool) as the cook's."""
        top = self.abs(rel_dir)
        for dirpath, _, files in os.walk(top):
            for fn in files:
                self.new.add(os.path.relpath(os.path.join(dirpath, fn), self.path).replace(os.sep, '/'))

    def keep(self, prefixes):
        """Keeps the files of the previous cook below these folders (a skipped step)."""
        self.new |= {rel for rel in self.old if rel.startswith(prefixes) and os.path.isfile(self.abs(rel))}

    def drop(self, prefixes):
        """Removes the files of the previous cook below these folders (a step that rewrites them all); files an
        earlier step of this cook wrote there stay."""
        for rel in sorted(self.old - self.new):
            if rel.startswith(prefixes) and os.path.isfile(self.abs(rel)):
                os.remove(self.abs(rel))

    def finish(self):
        for rel in sorted(self.old - self.new):
            p = self.abs(rel)
            if os.path.isfile(p):
                os.remove(p)
        with open(self.list_path + '.part', 'w', newline='\n') as f:
            f.write(''.join(r + '\n' for r in sorted(self.new | {'MANIFEST.sha256', 'COOK.txt'})))
        replace(self.list_path + '.part', self.list_path)


def in_repository(*rel):
    """A file of the repository this tool sits in, or None (the tool on its own)."""
    p = os.path.join(REPO, *rel)
    return p if os.path.exists(p) and os.path.isdir(os.path.join(REPO, 'Engine', 'Config')) else None


def copy_packages(args, src, out, log):
    """System/ from the input; the PC-format packages from the input (epic), --pc-packages (xbox) or converted
    from the disc (xbox); an archive disc's packages (umd)."""
    if args.source == 'umd':
        copy_archive_disc(args, src, out, log)
        return
    n = 0
    sysdir = find_ci(src, 'System')
    todo = []
    for f in sorted(os.listdir(sysdir)):
        p = os.path.join(sysdir, f)
        if os.path.isfile(p) and (f.lower().endswith(('.u', '.ini')) or f.lower() == 'packages.md5'):
            todo.append((p, 'System/' + f))
    for sub in ('Ladders', 'Localization'):
        d = find_ci(sysdir, sub)
        for dirpath, _, files in os.walk(d) if d else ():
            for fn in sorted(files):
                rel = os.path.relpath(os.path.join(dirpath, fn), sysdir).replace(os.sep, '/')
                todo.append((os.path.join(dirpath, fn), 'System/' + rel))
    for k, (p, rel) in enumerate(todo):
        say('    copying file %d of %d: %s' % (k + 1, len(todo), rel))
        n += out.copy(p, rel)
    # The script build reads Epic's Xbox inis from the game folder; a disc has none, the repository has Epic's.
    for ini in ('DefaultXbox.ini', 'DefUserXbox.ini'):
        if not find_ci(sysdir, ini):
            p = in_repository('Engine', 'Config', ini)
            if p:
                n += out.copy(p, 'System/' + ini)
                log.append('System/%s: from Engine/Config (the input has none)' % ini)
            else:
                log.append('System/%s: not on the input (only the script build reads it)' % ini)
    shipped = in_repository('patches', 'shipped.sha256')
    for line in open(shipped) if shipped else ():
        if line.strip() and not line.startswith('#'):
            h, name = line.split()
            p = out.abs('System/' + name)
            if os.path.isfile(p) and sha256(p) != h:
                log.append('System/%s: not the shipped package (sha256 differs from patches/shipped.sha256)' % name)
    say('  System/: %d files written' % n)

    if args.source == 'xbox' and not args.pc_packages:
        convert_packages(args, src, out, log)
        return
    root = src if args.source == 'epic' else os.path.abspath(args.pc_packages)
    xbox = []
    count = sum(len(files_in(root, rel, ext)) for rel, ext in PACKAGE_DIRS)
    number = 0
    for rel, ext in PACKAGE_DIRS:
        files = files_in(root, rel, ext)
        written = 0
        for p in files:
            number += 1
            say('    copying package %d of %d: %s/%s' % (number, count, rel, os.path.basename(p)))
            lic = package_licensee(p)
            if lic != 0:
                xbox.append('%s (%s)' % (p, 'not a package' if lic is None else 'licensee %d: Xbox format' % lic))
                continue
            written += out.copy(p, '%s/%s' % (rel, os.path.basename(p)))
        say('  %s/: %d packages, %d written' % (rel, len(files), written))
        log.append('%s/: %d packages from %s' % (rel, len(files), find_ci(root, rel)))
    if xbox:
        raise CookError('packages the engine cannot load:\n  ' + '\n  '.join(xbox))


def addon_wanted(name):
    """Whether an add-on's file is one the cook reads: a stream, a package or localisation."""
    ext = os.path.splitext(name)[1].lower()
    return ext == '.lin' or ext in PACKAGE_FOLDERS or ext in LOCALIZATION


def addon_files(root):
    return sorted(os.path.join(d, f) for d, _, files in os.walk(root) for f in files if addon_wanted(f))


def addon_packs(args):
    """The add-ons' packs, every folder holding files the cook reads: [(folder, [files])]. A pack whose files (names
    and contents) are another's (the copy for another region) counts once."""
    packs, seen = [], set()
    for root in args.addons:
        for d, _, files in sorted(os.walk(os.path.abspath(root))):
            mine = sorted(os.path.join(d, f) for f in files if addon_wanted(f))
            key = tuple((os.path.basename(p).lower(), sha256(p)) for p in mine)
            if mine and key not in seen:
                seen.add(key)
                packs.append((d, mine))
    return packs


def ini_sections(text):
    """An ini's lines grouped by section: [(header line or None, [lines])], line ends kept."""
    out = [(None, [])]
    for line in text.splitlines(True):
        if line.strip().startswith('[') and line.strip().endswith(']'):
            out.append((line, []))
        else:
            out[-1][1].append(line)
    return out


def merge_localization(base, extra):
    """base (a localisation file's bytes) with extra's keys: a key of a section base has replaces base's line,
    other keys go at the end of their section, new sections at the end. Latin-1 and the line ends are kept."""
    secs = ini_sections(base.decode('latin-1'))
    eol = '\r\n' if b'\r\n' in base else '\n'

    def key(line):
        return line.split('=', 1)[0].strip().lower() if '=' in line else None
    for head, lines in ini_sections(extra.decode('latin-1')):
        lines = [l if l.endswith('\n') else l + eol for l in lines if l.strip()]
        if head is None and not lines:
            continue
        name = head.strip().lower() if head else None
        match = [s for s in secs if (s[0].strip().lower() if s[0] else None) == name]
        if not match:
            if secs[-1][1] and secs[-1][1][-1].strip():
                secs[-1][1].append(eol)
            secs.append((head if head.endswith('\n') else head + eol, lines))
            continue
        body = match[-1][1]
        for line in lines:
            k = key(line)
            at = [i for i, l in enumerate(body) if k is not None and key(l) == k]
            if at:
                body[at[-1]] = line
            else:
                end = len(body)
                while end and not body[end - 1].strip():
                    end -= 1
                if end and not body[end - 1].endswith('\n'):
                    body[end - 1] += eol
                body.insert(end, line)
    return ''.join((h or '') + ''.join(ls) for h, ls in secs).encode('latin-1')


def copy_archive_disc(args, src, out, log):
    """An archive disc and its add-ons: the module archives expanded (their members are copied as they are, into the
    folders their archive paths name), System/'s localisation (merged with the add-ons'), Build.ini and the disc's
    inis, the Karma data and the boot pictures, the add-ons' packages and localisation."""
    import xumd
    sysdir = find_ci(src, 'System')
    expanded = os.path.join(out.work, 'umd')
    for f in sorted(os.listdir(sysdir)):
        if not f.lower().endswith(('.umd', '.gz')):
            continue
        try:
            a = xumd.Archive(os.path.join(sysdir, f))
        except (xumd.UmdError, OSError):
            continue
        with a:
            say('  expanding System/%s: %d members' % (f, len(a.items)))
            for k, item in enumerate(a.items):
                parts = item[0].replace('\\', '/').split('/')
                if '..' in parts or len(parts) != 2:
                    raise CookError('System/%s: a member outside the game folder\'s folders: %s' % (f, item[0]))
                say('    extracting member %d of %d: %s' % (k + 1, len(a.items), '/'.join(parts)))
                dst = os.path.join(expanded, *parts)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, 'wb') as g:
                    g.write(a.read(item))
        log.append('System/%s: %d members expanded' % (f, len(a.items)))
    packs = addon_packs(args)
    for d, files in packs:
        log.append('add-on %s: %s' % (d, ', '.join(os.path.basename(p) for p in files)))
    # the packages: the archive's members, then the add-ons' loose ones, each into its kind's folder
    todo = []
    for folder in sorted(os.listdir(expanded)) if os.path.isdir(expanded) else []:
        for fn in sorted(os.listdir(os.path.join(expanded, folder))):
            todo.append((os.path.join(expanded, folder, fn), '%s/%s' % (folder, fn), True))
    for _, files in packs:
        for p in files:
            ext = os.path.splitext(p)[1].lower()
            if ext in PACKAGE_FOLDERS:
                todo.append((p, '%s/%s' % (PACKAGE_FOLDERS[ext], os.path.basename(p)), False))
    # the packages only the linear-load streams hold, rebuilt with the archive's members as the known bytes
    loose = [p for _, files in packs for p in files if os.path.splitext(p)[1].lower() in PACKAGE_FOLDERS]
    # The disc's streams are its System/*.lin; the add-ons' come from their packs (a disc's own DLC/ is not walked
    # twice, and a region's copy of a pack counts once).
    cmd = [sys.executable, os.path.join(HERE, 'cook-lin-packages.py'), '--in', sysdir or src] + \
        [a for d, _ in packs for a in ('--in', d)] + ['--known', expanded] + \
        [a for p in loose for a in ('--known-file', p)] + ['--out', out.path, '--jobs', str(args.jobs)] + \
        [a for d in args.replay for a in ('--replay', os.path.abspath(d))]
    run_step(cmd, out.log('packages'),
             lambda l: l.startswith(('FAILED', 'cook-lin-packages')) or 'packages written' in l)
    rebuilt = 0
    for folder in ('Maps', 'StaticMeshes'):
        for p in files_in(out.path, folder, '.ut2' if folder == 'Maps' else '.usx'):
            out.new.add('%s/%s' % (folder, os.path.basename(p)))
            rebuilt += 1
    held = files_in(out.path, 'Held/Maps', '.ut2')
    for p in held:
        out.new.add('Held/Maps/%s' % os.path.basename(p))
    out.new.add('Maps/xbox-packages.txt')
    say('  %d packages rebuilt from the linear-load streams, %d maps held back in Held/Maps/ (an export the Xbox '
        'loaded is not placed; report: Maps/xbox-packages.txt)' % (rebuilt, len(held)))
    if args.replay:
        log.append('engine replays whose reads fill the rebuilt packages: %s' % ', '.join(
            os.path.basename(os.path.normpath(d)) for d in args.replay))
    log.append('Maps/, StaticMeshes/: %d packages rebuilt from the linear-load streams by cook-lin-packages.py; '
               'Held/Maps/: %d maps held back, not part of the game (report: Maps/xbox-packages.txt)' % (
                   rebuilt, len(held)))
    taken = {}
    for k, (p, rel, member) in enumerate(todo):
        if package_licensee(p) is None:
            raise CookError('%s: not a package' % p)
        if rel.lower() in taken:
            raise CookError('%s and %s are both %s' % (taken[rel.lower()], p, rel))
        taken[rel.lower()] = p
        say('    copying package %d of %d: %s' % (k + 1, len(todo), rel))
        if member:
            out.move(p, rel)
        else:
            out.copy(p, rel)
    say('  %d packages: %d archive members, %d from add-ons' % (len(todo), sum(t[2] for t in todo),
                                                                sum(not t[2] for t in todo)))
    # System/: the localisation and the inis; an add-on's localisation file the disc has too is merged into it
    texts = {}
    for f in sorted(os.listdir(sysdir)):
        if os.path.splitext(f)[1].lower() in LOCALIZATION:
            texts[f.lower()] = [f, os.path.join(sysdir, f), None]
    merged = []
    for _, files in packs:
        for p in files:
            f = os.path.basename(p)
            if os.path.splitext(f)[1].lower() not in LOCALIZATION:
                continue
            if f.lower() not in texts:
                texts[f.lower()] = [f, p, None]
                continue
            t = texts[f.lower()]
            if t[2] is None:
                with open(t[1], 'rb') as g:
                    t[2] = g.read()
            with open(p, 'rb') as g:
                t[2] = merge_localization(t[2], g.read())
            merged.append(p)
    n = 0
    for f, p, data in sorted(texts.values()):
        if data is None:
            n += out.copy(p, 'System/' + f)
        else:
            tmp = os.path.join(out.work, f)
            with open(tmp, 'wb') as g:
                g.write(data)
            out.move(tmp, 'System/' + f)
            n += 1
    if merged:
        log.append('System/: merged into the disc\'s localisation: %s' % ', '.join(merged))
    for name, dst in XBOX_INIS:
        p = find_ci(sysdir, name)
        if p:
            n += out.copy(p, 'System/' + dst)
            log.append('System/%s: the disc\'s System/%s' % (dst, name))
    say('  System/: %d localisation files (%d merged), %d written' % (len(texts), len(merged), n))
    for ext, folder, what in ROOT_FILES:
        found = [f for f in sorted(os.listdir(src)) if f.lower().endswith(ext) and os.path.isfile(os.path.join(src, f))]
        for f in found:
            out.copy(os.path.join(src, f), '%s/%s' % (folder, f))
        if found:
            say('  %s/: %d %s' % (folder, len(found), what))
            log.append('%s/: %s (%s)' % (folder, ', '.join(found), what))
    left = [f for f in sorted(os.listdir(src)) if f.lower().endswith('.xbe')]
    media = find_ci(src, 'Media')
    left += ['Media/' + f for f in sorted(os.listdir(media)) if not f.lower().endswith(('.xwb', '.xsb'))] if media else []
    if left:
        log.append('left out (Xbox programs and dashboard files the game does not read): %s' % ', '.join(left))


def convert_packages(args, src, out, log):
    """The disc's Xbox-format maps, textures, static meshes and animations as PC packages
    (cook-xbox-packages.py), written straight into the output folder."""
    cmd = [sys.executable, os.path.join(HERE, 'cook-xbox-packages.py'), '--in', src, '--out', out.path,
           '--jobs', str(args.jobs)] + (['--disc-tables'] if args.disc_tables else [])
    run_step(cmd, out.log('packages'), lambda l: l.startswith('FAILED'))
    bad = []
    for rel, ext in PACKAGE_DIRS:
        files = files_in(out.path, rel, ext)
        for p in files:
            if package_licensee(p) != 0:
                bad.append(p)
            out.new.add('%s/%s' % (rel, os.path.basename(p)))
        if files:
            say('  %s/: %d packages converted' % (rel, len(files)))
    out.new.add('Maps/xbox-packages.txt')
    if bad:
        raise CookError('converted packages not in PC format:\n  ' + '\n  '.join(bad))
    log.append('Maps/, Textures/, StaticMeshes/, Animations/: converted from the disc by cook-xbox-packages.py, '
               '%s (report: Maps/xbox-packages.txt)' % (
                   "with the disc's tables (--disc-tables)" if args.disc_tables else 'in the PC packages\' tables'))


def cook_audio(args, src, out, log):
    sounds = find_ci(src, 'Sounds')
    out.drop(('Sounds/', 'Music/'))
    if args.xbox_audio:
        n = 0
        for f in sorted(os.listdir(sounds)):
            if f.lower().endswith(('.xsb', '.xwb')):
                n += 1
                out.copy(os.path.join(sounds, f), 'Sounds/' + f)
        say('  Sounds/: %d Xbox banks (.xsb/.xwb) as shipped; the engine plays them, no Music/' % n)
        log.append('audio: the shipped Xbox banks, %d files from %s (--xbox-audio)' % (n, sounds))
        return
    cmd = [sys.executable, os.path.join(HERE, 'cook-audio.py'), '--src', src, '--out', out.path,
           '--cache', os.path.join(out.work, 'audio'), '--jobs', str(args.jobs)]
    if args.source == 'umd':
        # the packages' Sound objects checked against the cues (the report's USOUND lines)
        cmd += ['--packages', out.path]
    run_step(cmd, out.log('audio'), lambda l: l[:1].islower() or l.startswith('  '))
    out.adopt('Sounds')
    out.adopt('Music')
    log.append('audio: cook-audio.py from %s (report: Sounds/cook-report.txt)' % sounds)


def cook_movies(args, src, out, log):
    cooked = os.path.join(out.work, 'movies')
    cmd = [sys.executable, os.path.join(HERE, 'cook-movies.py'), '--src', src, '--out', cooked,
           '--jobs', str(args.jobs)]
    run_step(cmd, out.log('movies'), lambda l: 'unchanged' not in l)
    import json
    manifest = json.load(open(os.path.join(cooked, 'Movies', 'movie-manifest.json')))
    out.drop(('Movies/', 'Textures/Movies/'))
    n = 0
    for m in manifest['movies']:
        for o in m['outputs']:
            rel = o['file'].replace(os.sep, '/')
            out.move(os.path.join(cooked, rel), rel)
            n += 1
    for f in ('movie-manifest.json', 'cook-report.txt'):
        out.move(os.path.join(cooked, 'Movies', f), 'Movies/' + f)
    say('  %d movies -> %d files' % (len(manifest['movies']), n))
    log.append('movies: cook-movies.py from %s, %d movies, %d files' % (src, len(manifest['movies']), n))


def run_step(cmd, logfile, show):
    """Runs a step's tool, its whole output into logfile; its progress lines (cookprogress.py) and the lines show()
    picks go onto the console."""
    say('  running %s (log: %s)' % (os.path.basename(cmd[1]), logfile))
    with open(logfile, 'w') as lf:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=HERE)
        for raw in p.stdout:
            line = raw.decode('utf-8', 'replace')
            lf.write(line)
            lf.flush()
            if line.startswith(cookprogress.PREFIX):
                say('    ' + line[len(cookprogress.PREFIX):].rstrip())
            elif show(line):
                say('    ' + line.rstrip())
        rc = p.wait()
    if rc:
        # The end of the step's log, where its error is, and the hints for a file the system refused it.
        with open(logfile, errors='replace') as lf:
            tail = [l.rstrip() for l in lf.read().splitlines() if l.strip()][-5:]
        for l in tail:
            say('    | ' + l)
        if any('PermissionError' in l or 'Access is denied' in l for l in tail):
            for t in access_tips():
                say('  - ' + t)
        raise CookError('%s failed (exit %d): %s' % (os.path.basename(cmd[1]), rc, logfile))


def build_root(path):
    """The CMake build directory a binary was built in (a folder above it with a CMakeCache.txt), or ''."""
    d = os.path.dirname(path)
    for _ in range(4):
        if os.path.isfile(os.path.join(d, 'CMakeCache.txt')):
            return d
        d = os.path.dirname(d)
    return ''


# The inis a release ships in System/: the game's two (the disc's own name the Xbox drivers) and the editor's, which
# the editor's archive adds. Every other ini of the game folder is the input's (KeyBinds.ini, the per-class inis).
RELEASE_INIS = ('Default.ini', 'DefUser.ini', 'DefUnrealEd.ini')


def install_binaries(args, out, log):
    """--uc2-binary-path and --ucc-binary-path into System/. The game comes with the files it runs with: from a
    release folder, the release's inis (RELEASE_INIS) and the OpenAL library beside it; from a CMake build, the
    build's OpenAL library and patched script packages and the repository's copies of those inis (Engine/Config)."""
    copied = []
    scripts = []
    build = ''
    if args.uc2_binary_path:
        game = os.path.abspath(args.uc2_binary_path)
        if not os.path.isfile(game):
            raise CookError('--uc2-binary-path %s: no such file' % args.uc2_binary_path)
        files = [(game, os.path.basename(game))]
        build = build_root(game)
        if build:
            if not in_repository('Engine', 'Config'):
                raise CookError('--uc2-binary-path %s is in a build tree, whose inis are the repository\'s '
                                '(Engine/Config): run the cook from the repository' % args.uc2_binary_path)
            libdir = os.path.join(build, '_deps', 'openalsoft-build')
            inidir = os.path.join(REPO, 'Engine', 'Config')
        else:
            libdir = inidir = os.path.dirname(game)
        for name in ('libopenal.so.1', 'OpenAL32.dll'):
            p = os.path.join(libdir, name)
            if os.path.exists(p):
                files.append((os.path.realpath(p), name))
        inis = [(find_ci(inidir, f), f) for f in RELEASE_INIS]
        files += [(p, f) for p, f in inis if p and os.path.isfile(p)]
        if not any(f == 'Default.ini' for _, f in files):
            note = ('no Default.ini beside %s: System/ keeps the input\'s, whose drivers this build may lack (unpack '
                    'the whole release folder)' % args.uc2_binary_path)
            say('  warning: ' + note)
            log.append('binaries: warning: ' + note)
        for p, name in files:
            out.copy(p, 'System/' + name)
            copied.append(name)
        sdir = os.path.join(build, 'Scripts', 'System') if build else ''
        for f in sorted(os.listdir(sdir)) if sdir and os.path.isdir(sdir) else []:
            if f.endswith('.u') and os.path.isfile(out.abs('System/' + f)):
                out.copy(os.path.join(sdir, f), 'System/' + f)
                scripts.append(f)
        for d in ('Save', 'Cache'):
            os.makedirs(out.abs(d), exist_ok=True)
    if args.ucc_binary_path:
        ucc = os.path.abspath(args.ucc_binary_path)
        if not os.path.isfile(ucc):
            raise CookError('--ucc-binary-path %s: no such file' % args.ucc_binary_path)
        out.copy(ucc, 'System/' + os.path.basename(ucc))
        copied.append(os.path.basename(ucc))
    say('  System/: %s; script packages from the build: %s' % (', '.join(copied), ', '.join(scripts) or 'none'))
    log.append('binaries: %s' % ', '.join(copied))
    log.append('binaries: script packages %s' % (', '.join(scripts) if scripts else 'the shipped ones'))
    # The build strips its packages with its game folder's per-class inis (BUILD.md, "Script patches"): their config
    # defaults are that folder's where the inis differ from this one's.
    assets = ''
    cache = os.path.join(build, 'CMakeCache.txt') if build else ''
    for line in open(cache) if scripts and cache and os.path.isfile(cache) else ():
        if line.startswith('UE_ASSETS_DIR:'):
            assets = line.split('=', 1)[1].strip()
    if assets:
        differ = [ini for ini in ('Characters.ini', 'Gametypes.ini', 'Maplists.ini')
                  if find_ci(assets, 'System/' + ini) and os.path.isfile(out.abs('System/' + ini))
                  and sha256(find_ci(assets, 'System/' + ini)) != sha256(out.abs('System/' + ini))]
        if differ:
            note = ('the build\'s script packages were stripped with %s/System, whose %s differ from this folder\'s: '
                    'their config defaults are that folder\'s (configure the build with -DUE_ASSETS_DIR=<a folder '
                    'cooked from this input> for this folder\'s)' % (assets, ', '.join(differ)))
            say('  note: ' + note)
            log.append('binaries: note: ' + note)


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def tool_version():
    """The repository's commit, or the VERSION file the tool's archive carries."""
    if in_repository('.git') and shutil.which('git'):
        r = subprocess.run(['git', '-C', REPO, 'describe', '--tags', '--always', '--dirty'], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            return 'repository ' + r.stdout.decode().strip()
    try:
        with open(os.path.join(HERE, 'VERSION')) as f:
            return f.read().strip()
    except OSError:
        return 'unknown version'


def write_record(args, src, out, log):
    ff = (subprocess.run(['ffmpeg', '-version'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode(
        'latin-1').splitlines() or ['ffmpeg'])[0] if shutil.which('ffmpeg') else 'no ffmpeg'
    # --ask's answers stand in the command as if they had been given on it.
    cmd = sys.argv[1:]
    if args.ask:
        rest, skip = [], False
        for a in cmd:
            if skip or a == '--ask' or a.startswith(('--in=', '--out=', '--skip=')):
                skip = False
                continue
            skip = a in ('--in', '--out', '--skip')
            if not skip:
                rest.append(a)
        cmd = ['--in', args.input, '--out', args.out] + (['--skip', ','.join(sorted(args.skip))] if args.skip
                                                         else []) + rest + ['(asked)']
    lines = ['cook.py %s' % ' '.join('"%s"' % a if ' ' in a else a for a in cmd),
             'date: %s' % datetime.datetime.now().isoformat(timespec='seconds'),
             'source: %s, %s' % (args.source, os.path.abspath(args.input))] + [
                 'add-on: %s' % os.path.abspath(a) for a in args.addons] + [
             'tools: %s, %s, Python %s' % (tool_version(), ff, sys.version.split()[0]), ''] + log
    with open(out.abs('COOK.txt'), 'w', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    rels = sorted(r for r in out.new if r not in ('MANIFEST.sha256', 'COOK.txt'))
    # hashlib lets other threads run while it hashes, so the files are hashed --jobs at a time
    import concurrent.futures
    hashes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futs = {pool.submit(sha256, out.abs(rel)): rel for rel in rels}
        for k, fut in enumerate(concurrent.futures.as_completed(futs)):
            hashes[futs[fut]] = fut.result()
            say('    hashed file %d of %d: %s' % (k + 1, len(rels), futs[fut]))
    with open(out.abs('MANIFEST.sha256'), 'w', newline='\n') as f:
        for rel in rels:
            f.write('%s  ./%s\n' % (hashes[rel], rel))
    out.new |= {'COOK.txt', 'MANIFEST.sha256'}


def report(problems):
    for what, why, how in problems:
        say('  missing: %s\n    for: %s\n    install: %s' % (what, why, how))


def check_tools_step(args):
    STAGES.start(1)
    problems = check_tools(args)
    report(problems)
    if problems:
        raise CookError('%d tool(s) missing: install them and run again' % len(problems))
    say('  Python %s, the scripts%s%s: ok' % (
        platform.python_version(), ', the PC tables' if args.source not in ('epic', 'umd') and not args.disc_tables
        else '',
        ', ffmpeg and ffprobe' if ffmpeg_steps(args) else ''))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--in', dest='inputs', action='append', default=[],
                    help='the input: a disc image, a disc folder or Epic\'s tree; again: an add-on folder (an archive '
                         'disc\'s downloadable content)')
    ap.add_argument('--out', help='the game folder to write')
    ap.add_argument('--source', choices=('epic', 'xbox', 'umd'), help="the input's kind, when it is not recognised")
    ap.add_argument('--pc-packages', default='', help='xbox: take the PC-format packages from this folder instead '
                                                      'of converting the disc\'s')
    ap.add_argument('--disc-tables', action='store_true', help="xbox: keep the disc's package tables (no network "
                                                               'play with the PC game folder)')
    ap.add_argument('--xbox-audio', action='store_true', help='the shipped .xsb/.xwb instead of cooked audio')
    ap.add_argument('--uc2-binary-path', default='', help='also copy the game (uc2.bin or uc2.exe) into System/, with '
                                                          'the inis and OpenAL library it runs with; the cook itself '
                                                          'does not run it')
    ap.add_argument('--ucc-binary-path', default='', help='also copy UCC (ucc-bin or ucc.exe) into System/')
    ap.add_argument('--skip', default='', help='comma list of steps to leave out: audio, movies')
    ap.add_argument('--replay', action='append', default=[],
                    help="Unreal Championship: an engine replay of one map's stream (its packages and reads.txt), "
                         'whose reads fill what the stream cut does not place; repeatable')
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument('--check', action='store_true', help='a dry run of the tools and the input\'s checks, write '
                                                         'nothing')
    ap.add_argument('--ask', action='store_true', help='check the tools, then ask for the input and the game folder '
                                                       'when they are not given (cook.cmd does this)')
    args = ap.parse_args()
    args.input = args.inputs[0] if args.inputs else None
    args.addons = args.inputs[1:]
    args.skip = {s for s in args.skip.split(',') if s}
    if args.skip - {'audio', 'movies'}:
        ap.error('--skip takes audio and movies')
    if not args.check and not args.ask and not (args.out and args.input):
        ap.error('--in and --out are needed (or --check, or --ask)')
    # A path the console cannot show comes out with '?' in it instead of stopping the cook.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    if args.pc_packages and args.source == 'epic':
        ap.error('--pc-packages is for a disc (Epic\'s tree has its own)')

    img = None
    try:
        if args.ask:
            # The tools a disc needs (Epic's tree needs fewer) are checked before the questions.
            check_tools_step(args)
            if not ask(args):
                return 0
        listing = None
        if args.input:
            listing, img = open_input(args)
            kind = looks_like(listing) if img is None or looks_like(listing) == 'umd' else 'xbox'
            if args.source and kind and kind != args.source:
                raise CookError('%s looks like %s, not --source %s' % (
                    args.input, {'epic': "Epic's source tree", 'xbox': 'an Xbox disc',
                                 'umd': 'an archive disc'}[kind], args.source))
            if args.addons and (args.source or kind) != 'umd':
                raise CookError('add-ons (a second --in) go with an archive disc only')
            args.source = args.source or kind
            # An archive disc folder that carries its downloadable content in DLC/ needs no second --in.
            if args.source == 'umd' and not args.addons and img is None and os.path.isdir(args.input):
                dlc = find_ci(args.input, 'DLC')
                if dlc and os.path.isdir(dlc):
                    args.addons = [dlc]
            if not args.source:
                raise CookError('%s is neither an Xbox disc nor Epic\'s tree (--source says which)' % args.input)

        if not args.ask:
            check_tools_step(args)
        if not args.input:
            say('check: ok (--in <input> checks the input too)')
            return 0

        STAGES.start(2)
        problems = check_input(args, listing)
        err = try_movie(args, listing, img) if not problems else None
        if err:
            problems.append('ffmpeg could not decode the movies: %s (%s)' % (err, ffmpeg_hint()))
        err = check_space(args, listing, img) if args.out else None
        if err:
            problems.append(err)
        for p in problems:
            say('  problem: ' + p)
        if problems:
            raise CookError('the input does not fit: %s' % args.source)
        say('  %s: %s%s' % (args.source, os.path.abspath(args.input), ' (a disc image)' if img else ''))
        if args.check:
            say('check: ok')
            return 0

        out = Output(os.path.abspath(args.out))
        out.open()
        try:
            src = extract(args, img, out.work, listing) if img is not None else os.path.abspath(args.input)
            if img is not None:
                img.close()
                img = None
            log = []
            STAGES.start(3)
            copy_packages(args, src, out, log)
            STAGES.start(4, ' (skipped: an earlier cook\'s audio stays)' if 'audio' in args.skip else '')
            if 'audio' not in args.skip:
                cook_audio(args, src, out, log)
            else:
                out.keep(('Sounds/', 'Music/'))
            STAGES.start(5, ' (skipped: an earlier cook\'s movies stay)' if 'movies' in args.skip else '')
            if 'movies' not in args.skip:
                cook_movies(args, src, out, log)
            else:
                out.keep(('Movies/', 'Textures/Movies/'))
            binaries = args.uc2_binary_path or args.ucc_binary_path
            STAGES.start(6, '' if binaries else ' (none asked: put the game\'s binaries into System/)')
            if binaries:
                install_binaries(args, out, log)
            STAGES.start(7)
            write_record(args, src, out, log)
            out.finish()
            STAGES.end()
        finally:
            out.close()
        start = os.path.basename(args.uc2_binary_path)
        if not start:
            run = '; next: the game\'s release into it (README.md, "Quick steps")'
        elif distro() == 'windows':
            run = '; start %s' % os.path.join(out.path, 'System', start)
        else:
            run = '; run: cd %s/System && ./%s' % (out.path, start)
        say('done in %s: %s (%d files)%s' % (STAGES.total(), out.path, len(out.new), run))
        return 0
    except CookError as ex:
        say('cook.py: %s' % ex)
        return 1
    except OSError as ex:
        say('cook.py: ' + os_error_help(ex))
        return 1
    except (KeyboardInterrupt, EOFError):
        say()
        say('cook.py: stopped')
        return 1
    finally:
        if img is not None:
            img.close()


if __name__ == '__main__':
    sys.exit(main())
