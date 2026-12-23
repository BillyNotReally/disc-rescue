# disc-rescue

Gets as much as possible off a damaged data CD or DVD, on Linux. It came out of rescuing a few dozen old photo discs
from the 2000s that normal copying gave up on.

```sh
sudo ./disc-rescue rescue ~/discs      # put the disc in first. Run it again to go on, also with the disc in another drive
```

You end up with a folder for the disc: `files/` with everything that is whole, `incomplete/` with files that still have gaps (the
gaps as zeros), and a list of what is missing.

**On Windows or a Mac?** Use [dvdisaster](https://github.com/speed47/dvdisaster/releases) instead: it has a window and buttons, and
also goes on with the same disc in a second drive.
[Step by step](https://memories.repair/guides/read-damaged-cd-dvd-dvdisaster?from=disc-rescue#windows).

## What it does

1. **Copies the disc** with [ddrescue](https://www.gnu.org/software/ddrescue/), skipping the bad spots.
2. **Reads the disc's file list** from the copy and works out which missing sectors belong to which file.
3. **Reads those sectors raw** (CDs): the whole 2352 bytes with the drive's error flags, files closest to complete first. A sector
   goes into the copy only when its own checksum proves it right.
4. **Rebuilds sectors that never read cleanly** from all saved reads, of all drives together, using the error correction every CD
   sector carries. Again only what proves itself is used.
5. **Writes the files out.** If the file list itself can't be read, photos are found by their JPEG start.

Everything is kept, so you can stop with Ctrl-C at any time and go on later. **A second drive does more than many attempts in the same
one:** drives differ a lot in what they can read, and their saved reads add up.

```sh
./disc-rescue status  ~/discs/NAME     # what the copy has, which files still have gaps
./disc-rescue rebuild ~/discs/NAME     # try again to rebuild sectors from the saved reads (no drive needed)
./disc-rescue export  ~/discs/NAME     # write the files out again
```

`./disc-rescue rescue --help` shows the settings.

## What you need

Linux, Python 3.8 or newer, and root (for the raw reads).

```sh
sudo apt install gddrescue sdparm      # Debian, Ubuntu. Fedora, Arch: ddrescue sdparm
```

## How well it works

On one real CD that a normal copy gave up on: 96.7% after 15 minutes, 99.67% after an hour and a quarter in the first drive. On
another, combining the saved reads of three drives rebuilt 262 more sectors and completed 13 more photos.

It is a prototype, honestly:

- **Little tried.** The method was worked out on a few dozen discs and three drives; this command itself has run on two real discs in
  two drives. Yours may behave differently.
- **DVDs only get the ordinary copy**, and so do CDs that aren't plain data CDs (Kodak Picture CD, for example).
- Discs with only a UDF file list (some DVDs, drag-and-drop discs): photos are found by their start, without names.
- A badly damaged disc can take hours, sometimes days. If the drive gets hot, stop and let it cool.

It only ever reads from the disc. It switches the drive's "return data anyway" setting on for the raw reads, and back off when it
ends.

## Photos that still have gaps

One missing sector is enough to turn the rest of a photo grey, shift it sideways or change its colours, though most of the picture is
still in the file. That can usually be repaired, for example on [memories.repair](https://memories.repair/?from=disc-rescue): checking a
photo and a preview are free, downloading a repaired one costs money. That site is mine; disc-rescue is free, works without it, and
sends nothing anywhere.

## Tests

```sh
python3 -m unittest discover -s tests  # no drive needed: made-up discs in a made-up drive
```

## Licence

MIT, see [LICENSE](LICENSE). No warranty: if a disc matters a lot, consider a professional before you try many times yourself.
ddrescue and sdparm are separate programs with their own licences.

The code was written with the help of an AI assistant (Claude) during a real rescue.
