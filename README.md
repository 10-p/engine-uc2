# engine-uc2: Unreal Championship 2 portable engine

Unreal Championship 2: The Liandri Conflict (Unreal Engine 2 build 2226 "Avaris", package version 151), from Epic's
Xbox/Win32 source tree, for Linux, Windows (MinGW-w64), the Web (Emscripten) and Android. Source only: the game content
(maps, textures, sounds, movies and the shipped script packages) comes from your own copy of the game and is never
tracked. The repository holds no UnrealScript either, only our changes to the scripts as patch sets
([`patches/`](./patches/README.md)), which the build applies to scripts decompiled from your shipped `.u` files.

- Building: [`BUILD.md`](./BUILD.md)
- Cooking the game folder from Epic's tree or the Xbox disc: [`tools/README.md`](./tools/README.md)
- Configuration defaults and why they differ from Epic's: [`Engine/Config/README.md`](./Engine/Config/README.md)
- The script patch sets: [`patches/README.md`](./patches/README.md)
- How the Epic tree was imported: [`docs/SOURCE-LAYOUT.md`](./docs/SOURCE-LAYOUT.md)
- Agent guide: [`CLAUDE.md`](./CLAUDE.md)
- `docs/porting/` holds the port's notebooks: records kept as history, not the current state.

## Changes from the original source

- **WebAssembly build**: the engine as `SDLLaunch.{js,wasm,data}` plus `meta.json`, on a worker with WasmFS fed by
  the host and WebGL 2; package loads and a failed map fail soft; `ucc-bin.js` runs the
  commandlets under Node.
- **SDL2 client** (`SDL2Drv`) in place of WinDrv: windows, keyboard, mouse, text input and game pads.
- **OpenGL renderer** (`UC2GLDrv`): Epic's D3DDrv carried onto OpenGL 2 with framebuffer objects, the Xbox pixel
  shaders translated to GLSL, gamma in a present pass, multisampling.
- **Native OpenGL 4.1 / OpenGL ES 3.0 / WebGL 2 binding** (`UC2GL4Drv`, `-OPENGL4RENDERER`): the same driver without GL4ES. A
  small layer keeps the matrices, lights, fog, alpha test and vertex arrays the driver still sets, translates its GLSL,
  links programs in the background and transcodes DXT textures to ASTC or ETC2 for a GPU without S3TC.
- **GL4ES renderer** (`UC2GL4ESDrv`): the same driver on OpenGL ES 3 / WebGL 2 (natively ES 2 as the fallback)
  through gl4es; the web renderer, and the `-GL4ES` device on Linux. gl4es builds a new fixed-function program in the
  background; meanwhile a draw into the main framebuffer that needs it is made with the last ready program of its
  name, which the driver gives each fixed-function pass (`gl4es_drawName`: the material, the mesh's own vertex and
  index data, the first index and the pass), else of the identity gl4es infers, and is skipped with neither.
- **Null renderer**: Epic's `NullRenderDevice`, chosen by the ini, by `-NULLRENDERER`, or when the ini names a device
  the build lacks.
- **WebRTC net driver** (`WebRTCDrv`, web only): engine packets over the frontend's data channels; the System Link
  page lists the broker's servers.
- **OpenAL Soft audio** (`UC2ALAudio`): the Xbox XACT device (cues, music, zone reverb, voice pool) on OpenAL Soft,
  from the cooked sound data or the shipped Xbox banks; a pause holds the cues playing when the game pauses (music
  plays on, a cue started meanwhile plays as usual) until the game resumes or the level changes.
- **64-bit and ARM**: LP64 builds (x86_64 Linux and Windows, arm64 cross, Android arm64 and x86_64) on the shipped
  32-bit script layout, with the C++/script layout checked at load on every pointer width.
- **Android build**: a Gradle/NDK project (`Android/`) for Android 7.0 and later: the engine as `libUC2.so` under SDL's activity, rendering through
  GL4ES on OpenGL ES 3, sound on OpenSL ES, the game folder copied into internal storage from a folder chosen with the
  system's folder picker (or read in place from shared storage), a resolution scale up to supersampling, an exit prompt
  on Back, an on-screen pad that is a virtual SDL controller (the mouse is off), hidden while a real pad is used and
  back on a touch, gyro aiming (a launcher switch, off by default, with horizontal and vertical sensitivities) that
  turns the view linearly, slowed by the zoom as the mouse is, leaves the pad's mode alone and is never pulled back by
  the pitch's auto-centring, and a suspended game in the background (no tick, the OpenAL device paused).
- **Windows build**: MinGW-w64 cross builds (i686 and x86_64), statically linked, no runtime DLL but OpenAL's; the game
  and the editor declare one DPI awareness for the whole process (per-monitor), so Windows never scales their windows.
- **UCC on every desktop build**: `ucc-bin` (Linux) and `ucc.exe` (Windows), 32- and 64-bit, beside the game: the
  dedicated server and the commandlets.
- **The editor** (`UnrealEd.exe`, i686): Epic's UnrealEd, Window and WinDrv built with MinGW, its viewports drawn by the
  OpenGL renderer through WGL (`UC2WGLDrv`) in place of D3DDrv, with viewport hit testing (click selection); it ships
  with what it needs beyond a game folder cooked from the retail disc (its button bar's bitmaps and splash, from
  Epic's drop); on such a folder, which has no `WarfareFonts.DefaultFont`, its text is in the game's own font. A map
  cooked from the disc, which has no brushes, opens after a warning: its actors can be edited and the map saved, its
  BSP geometry cannot be changed or rebuilt.
- **GCC/Clang portability**: Epic's MSVC code builds with GCC, Clang (Emscripten) and MinGW unchanged in behaviour.
- **Keyboard and mouse**: PC bindings, menus driven by keyboard and mouse (the pointer selects the menu item under it
  and a click acts on that item alone: a click on a panel's background, a caption, a disabled item or a list's empty
  space does nothing; a click outside a dialog is its way out, B or its OK, never a click on the page below, and nothing
  on a box whose cancel is all it offers (the network's waiting box, whose cancel asks to forfeit); a click on a button
  hint (a dialog's, the footer's, one in a panel) is that hint's pad button, but another player's hint takes none (the
  mouse is player one's), and the pointer over a hint selects nothing; a collapsed Arena panel is inert to the mouse, no
  hover focus, no row, no wheel and no hint, and a click on it opens it; while the Arena's mutators are up, the rest of
  the page (its other panels, its header) but the footer's hints is inert the same way and a click there closes the
  mutators as the pad's B does, patch set menu-mouse), the pad's Back on C where a page shows its hint (the character
  page's bot switch, the dedicated server's scoreboard) and nowhere else, the console on the key left of 1, the PC
  mouse look of the mouse-look patch set; while player one uses the keyboard or the mouse the pad's button glyphs
  show the keys that do
  the same, the scoreboards' White and Black hints (textures of their own, `Canvas.DrawTile`) too, whose keys (V and
  C by default) turn the scoreboard's pages as the pad's White and Black do (`UnKeyGlyphs.cpp`, patch set key-glyphs);
  in the coup de grace's button prompts (the timed sequences of
  `UCPlayerController.InputRequests`) a held key or mouse button counts as a pad button when the two bindings start
  with the same command, the rule by which the key glyphs pick the key they show (`USDL2Viewport::GetAnalogButtonAmount`:
  Space for A, the mouse buttons for the triggers), and the movement keys give the left stick's directions (the
  mouse-look set); while player one is on the keyboard and mouse (their last device, as the key glyphs show it) the
  pitch's auto-centring waits, with the shipped scripts too (`USDL2Viewport::UpdateInput` holds
  `UCPlayerController.fAutoCenterCount` at zero), and with the pad it is Epic's. Ctrl+V and Shift+Insert paste the
  clipboard's text (natively the system's, on the web the page's paste event) into the text field that has the
  keyboard and nowhere else: the console's line, which is also the in-game chat, or the menus' field of the on-screen
  keyboard pages, as the keys type it (Latin-1 without control characters, up to the field's length;
  `Engine/Inc/UnPaste.h`).
- **Split screen and four pads**: up to four players in one window, joining from the menus or a match; players three
  and four on the character page (players34). The split views' reduced detail (`SplitScreenFullDetail=False`) removes
  the actors of the higher detail levels as the Xbox does, and no static light: as on the Xbox, a static light stays at
  every detail level (`ALight::PostLoad`), since the lightmaps, the static mesh lighting and the BSP leaves use it.
- **The roster's bots on the character page**: the eight fighters of `UCCharacters.u` without a slot of their own
  (Corrosion, Korig, Mirage, Hyena, Nepthys, Ra, Memphis, Darius), each the bot of a slot of its weight class: the pad's
  Back there (C on the keyboard, a click on its hint) switches the slot between its own character and its bot once
  the bot is unlocked, X stays the switch to the X variant; the match plays the bot (alone, in split screen, over the
  network), the profile and User.ini keep the slot's own character (bot-variants).
- **Wide windows**: the 640x480 menus and HUD in the largest centred 4:3 box of the window or of a split view, the
  view Hor+; the HUD's left and right groups at the view's sides and its centred items on its centre, the console's
  typing line across the window, the announcement band a gradient under shadowed texts (the status bar's text, which
  Epic's opaque band covers, left out while the band shows the match-begin countdown), it and the status bar on the
  view's bottom edge (wide-hud). In the scaled box the text drawn in Epic's Normal style from the font's one-bit pages
  (the HUD's message lines, the console's typing line) is blended as the Alpha style's text is, not alpha tested into
  stepped edges (`UnCanvas.cpp`).
- **Custom maps and mutators**: maps dropped into the map paths appear in the game's lists; a mutator's package joins
  the server's package map.
- **A missing map**:
  - `UGameEngine::LoadMap` stops at a local map whose package file is missing, before it lets go of the current level.
  - Epic's failure dialog then names the map: "Failed to enter <map>: Can't find file for package '<map>'". OK goes
    back to the menus.
  - At start-up the native game ends with that message, and the web build brings up the menus with the dialog.
  - The custom map lists never offer a map with no name (missing-maps).
- **Script patch sets**: the build decompiles the shipped `.u`, applies `patches/` and compiles the packages they
  change, proved equal to the shipped bytecode plus Epic's load-time patches.
- **Game folder from the Xbox disc** (`tools/cook.py`): the game folder the engine runs from, made from the game's
  Xbox disc (an image or its files) or Epic's tree: the maps, textures, meshes and animations as PC packages that
  play with the PC game folder's, the sound and music as Ogg Vorbis, the movies as Ogg Theora; it needs Python 3.8
  and ffmpeg and ships as a zip for players ([`tools/README.md`](./tools/README.md)).
- **Native script compiler**: `ucc make` (Linux i386 and x86_64, MinGW i686) compiles packages equal to the shipped
  ones, the same bytes at both pointer widths.
- **Theora movies** (`UC2Movie`): the XMV movies cooked to Ogg Theora/Vorbis and played full screen, on materials and
  as the loading screen.
- **Save games**: player profiles in Epic's layout on every platform, portable between 32- and 64-bit builds.
- **Languages**: every cooked language from `[Engine.Engine] Language` (menus, voices, movie tracks).
- **Xbox post-processing on PC**: distortion, emissive glow, bloom, depth of field, the camera effects and dynamic
  gamma, plus the Xbox shadows, projectors and three-layer terrain.
- **Translucent foliage in depth order** (`[Engine.GameEngine] SortAlphaBlended`, default `True`; the Xbox build has
  no such sort and a compiled `False`): an alpha-blended static mesh section, which writes no depth, draws its separate
  objects (its triangles joined by shared vertices and by meeting bounding boxes: a canopy, a tree, a pane) back to
  front from the eye, as the translucent list orders actors, each object's triangles in their stored order, the order
  its artist layered them in (the Xbox draws the whole section in the stored order, and DM-Remnant holds all its tree
  tops in one mesh); an alpha-blended terrain decoration layer draws back to front whatever its `DrawOrder`
  (CTF-Downfall's grass is set to front to back), and opaque and masked layers keep theirs (`DrawSortedSection`,
  `ATerrainInfo::RenderDecorations`). `False` gives the Xbox's order.
- **Xbox Live content**: the alternate skins and the downloadable maps in the game folder are available.
- **The Xbox's level unload**: `UGameEngine::UnloadMap` collects the old level before the next map loads, on every
  platform (`WITH_LEVEL_PURGE_ON_UNLOAD`; the unloading of the Xbox texture files stays the Xbox's), so a map loaded
  again (RESTART MATCH, `?Restart`) never replaces the objects of a live copy of itself.
- **Network**: `[IpDrv.TcpNetDriver] MaxConnPerIPPerMinute` limits the new connections from one address (5; below 0 no
  limit); status queries are answered 8 at once and then one a second for an address, 100 a second for the server. On
  a server's level, scripts cannot start programs (`RELAUNCH`, addresses other than http and https) or run
  commandlets, choose the folder of a file they write, or change the System's settings and the sound driver's
  `WaveFile`: those are set in the ini file. A key or an alias does not run `RELAUNCH`. `[ufront.Servers]
  OriginalServerScripts=True` in the ini file gives a server's scripts, keys and `RELAUNCH` what the original game
  lets them; `OriginalServerSaves=True` lets an online game be saved. Both are read at the start and cannot be changed
  from the game.
- **Portable platform layer**: Core's Unix layer (Linux, MinGW, Emscripten) with UC2's platform contract.
- **Player log**: status lines, warnings, errors and console-command answers; the port's diagnostic and repeated lines
  (AutoFOV, dynamic gamma, resize and framebuffer, GL capabilities and programs, movies, network statistics, audio
  timing, SaveConfig traces, UI scale) only with `-UFRONTLOG` ([`BUILD.md`](./BUILD.md), "The log").

The features of every engine of the frontend, with this one's, are listed in the frontend's change inventory
(`<repo>/../unreal-frontend-arch-private/docs/14-change-inventory.md`).

## Status

Linux x86 (32-bit, the reference) and x86_64 play: every map loads, menus, matches with bots, effects, sound,
movies, controls, split screen and network play. Windows builds run under wine here and have not been run on Windows
itself; the editor, under wine, opens a map, selects surfaces, actors and wireframe lines by clicking, and browses
textures and static meshes. The web build boots and plays in the frontend's browser specs (target `uc2`). The arm64 cross build builds and
its `ucc-bin` runs under qemu; it has not been run on arm64 hardware. The Android build (arm64) boots to the menus
and plays a match with bots on a Pixel 7 Pro (Android 17), from shared storage.

## Building

`cmake --preset native && cmake --build build-native -j8` (the game folder beside the repo, or
`-DUE_ASSETS_DIR=<dir>`). Every preset, the web artifact and the script build: [`BUILD.md`](./BUILD.md).

## Credits

- Epic Games: the Unreal Championship 2 "Avaris" source tree (Xbox/Win32) this engine is built from.
- This engine shares its platform layer, SDL2 client and WebRTC driver with engine-ut2004 (Epic's UT2004 source and
  its Linux port by Loki Software and Ryan C. Gordon), which in turn adapted fgsfdsfgs/UE1's SDL key map.
- ptitSeb: gl4es (fork 10-p/gl4es), on Ryan Hileman's glshim.
- OpenAL Soft (Chris Robinson, kcat; LGPL), SDL2, Xiph.Org (Ogg, Vorbis, Theora), zlib (Jean-loup Gailly, Mark
  Adler), Doug Lea's dlmalloc (inside Epic's code), Emscripten.
- The runesofwar.net setup guide: the PC ini defaults the shipped inis follow.
- Reference tools, not shipped: xemu, extract-xiso (XboxDev), the Xbox SDK.

## Trademarks

Unreal Engine, Unreal Championship 2: The Liandri Conflict and related trademarks or copyrights are owned by Epic
Games. This repository is not affiliated with or endorsed by Epic Games. Do not use for commercial purposes.
