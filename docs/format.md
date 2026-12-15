# GarageBand / Logic `ProjectData` Binary Format Notes

> **Status:** Community reverse-engineered specification (unofficial, read-only).  
> **Tested on:** macOS GarageBand 10.4.15 (`BundleVersion = 2`), real multi-track projects (`meaningful_stone.band` 1.2 GB, `18i8 meaningful_stone.band`, and isolated fader/mute diffs `pd_0..pd_4`).

`bandgit` treats `Alternatives/000/ProjectData` as **strictly read-only** for inspection and diffing. Snapshots and restores always store and reconstruct `ProjectData` **byte-for-byte**, so unknown chunks or future GarageBand updates can never corrupt a project.

---

## 1. `.band` Package Anatomy

A macOS `.band` file is a directory bundle:

| Path | Format | Typical Size | Role |
|---|---|---|---|
| `projectData` | XML `NSKeyedArchiver` plist | ~170 KB | Legacy/root wrapper |
| `Resources/ProjectInformation.plist` | Binary plist | ~220 B | GarageBand version (`LastSavedFrom`), bundle version |
| `Alternatives/000/ProjectData` | Proprietary binary | 500 KB – 2 MB | **Core song/mixer/plugin/region database** (changes on every save) |
| `Alternatives/000/MetaData.plist` | Binary plist | ~900 B | BPM, Key, Sample Rate, Track count, `AudioFiles` (used stems!), `UnusedAudioFiles` |
| `Alternatives/000/DisplayState.plist` | Binary plist | ~3 KB | Window/zoom UI state |
| `Alternatives/000/DisplayStateArchive` | Binary plist | ~5 KB | UI archive |
| `Alternatives/000/WindowImage.jpg` | JPEG | ~200 KB | Project thumbnail |
| `Alternatives/000/Undo Data.nosync/` | Directory | Variable | **Excluded from snapshots** |
| `Media/Audio Files/*.wav` | Read-only WAV | 100 MB – 2 GB+ | Immutable audio stems (`-r--r--r--`) |
| `Media/Audio Files/*.mamd` | AIFF/IFF | ~26 KB | Flex/metadata cache |

**Key insight:** Audio stems in `Media/Audio Files/` are immutable, while per-save deltas (`ProjectData` + UI plists) are ~1 MB (~200 KB compressed). Content-addressed chunking makes version history almost free!

---

## 2. `ProjectData` Container & FourCC Tags

- **Root magic:** `23 47 C0 AB` at offset `0x00` (appears 3 times in container headers, not a generic chunk delimiter).
- **Song tag:** `gnoS` (reversed ASCII `"Song"`) at offset `+24` (`0x18`).
- **Structural tags:** 4-byte reversed ASCII FourCC followed by version/type bytes matching `[A-Za-z]{4}[\x01\x02\x03]\x00`:

| Raw Bytes | Reversed Name | Meaning |
|---|---|---|
| `gnoS` | `Song` | Root song header |
| `ivnE` | `Envi` | Environment objects (tracks, aux buses, master) |
| `nCuA` | `AuCn` | Audio connection / routing records |
| `vEuA` | `AuEv` | Automation / mixer event blocks |
| `gRuA` | `AuRg` | Audio regions |
| `lFuA` | `AuFl` | Audio file references |
| `UCuA` | `AuCU` | Channel strip Audio Unit / plugin slots |
| `qSvE` | `EvSq` | Event sequences |
| `qeSM` | `MSeq` | MIDI sequences |
| `karT` | `Trak` | Track sequence containers |
| `lytS` | `Styl` | Score/staff styles |
| `tSxT` | `TxSt` | Text styles |

---

## 3. Header Noise & Mute Flag

Measured from repeated identical saves (`pd_1` → `pd_4`, all 659,870 bytes):

- **Offset `92..99`**: Save timestamp / counter (changes on every save — ignored by diff).
- **Offset `196..197`**: Toggles `00 30` ↔ `00 38` between saves (ignored by diff).
- **Offset `282` (`0x11a`)**: State/mute flag byte. Isolated mute toggle on `Drum Right #48` (`pd_3` → `pd_4`) changed **1 single byte** in the entire 659 KB file: `0x06` → `0x04` (bit `0x02` cleared).

---

## 4. Environment Track Table (`ivnE` / `Envi`)

User-visible track names (e.g., `"Drum Right #48"`, `"Keys #42 - Low"`) live inside `ivnE` chunks:

| Relative Offset | Size | Field |
|---|---|---|
| `+0` | 4 B | Tag `ivnE` |
| `+118` | `u16 LE` | Audio track slot ID (steps by `+64` / `0x40` per audio track: `11, 77, 141, 205, 269, ...`) |
| `+190..+191` | 2 B | Channel kind: `(128, 16)` = Audio Track, `(0, 0)` = Aux Bus (`Ambience`, `Small Hall`), `(0, 20)` = Master Out, `(0, 24)` = Master Track |
| `+194` | `u8` | Track name byte length |
| `+196` | `len` B | UTF-8 / Latin-1 track name |

Audio tracks (`kind == (128, 16)`) appear in exact 1-based channel order matching `" Audio 1"`, `" Audio 2"`, ..., `" Audio N"`.

---

## 5. Audio Channel Strip Records (`" Audio N"`)

Each audio channel strip is anchored by a 16-byte fixed space-prefixed ASCII label `" Audio N\x00..."`:

| Relative Offset | Size | Field |
|---|---|---|
| `+0..+15` | 16 B | `" Audio 1\0..."`, `" Audio 2\0..."`, ... |
| `+16..+19` | 4 B | Signature: `ab f7 d7 cf` = active track, `ab f7 d3 cf` = unused/empty slot |
| `+20..+23` | 4 B | Channel flags (`u32 LE`, typically `04 00 00 00`) |
| `+25` | `u8` | **Integer fader volume** (`0..127`; `90` / `0x5a` = `0.0 dB` nominal, `127` / `0x7f` = `+6.0 dB`, `0` = `-∞ dB`) |
| `+29` | `u8` | **Pan** (`0..127`; `64` / `0x40` = Center `C`, `<64` = Left, `>64` = Right) |
| `+56..+59` | `u32 LE` | **High-resolution fader volume**: `byte[3]` = integer volume (`+25`), `bytes[0..2]` = 24-bit fractional sub-step (`/ 2^24`). Verified: `pd_2→pd_3` changed `00 00 00 7f` (127.0) → `28 b1 16 6e` (`0x6e16b128` = `110.089`). |

### Plugin & EQ Slots (`UCuA`)

Immediately following the channel strip header are `UCuA` blocks representing insert slots:
- Contains ASCII plugin names (`Noise Gate`, `Compressor`, `Channel EQ`, `Limiter`, etc.) and preset names (`HiFi Drums.pst`, `default.pst`, `#Custom#`).
- Embedded `bplist00` (`NSKeyedArchiver`) blobs hold detailed Audio Unit / Smart Control dictionaries.
- `bandgit` extracts plugin names + presets and computes a SHA-256 digest per slot so any EQ curve or compressor knob tweak is detected cleanly in diffs.

---

## 6. Contributing New Field Discoveries

Want to help decode per-track solo bits, exact EQ band frequencies, MIDI notes, or Logic Pro `.logicx` extensions?

1. Clone a `.band` safely with APFS copy-on-write: `cp -cR project.band test.band`
2. Change **one** setting in GarageBand and press `Cmd+S`.
3. Compare `Alternatives/000/ProjectData` before/after and open an issue using our **Format Discovery** template!
