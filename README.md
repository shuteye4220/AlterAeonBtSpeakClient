# Alter Aeon client (MUSH-Z on Linux and the BTSpeak)

Runs the MUSH-Z sound pack's own Lua scripts unchanged, outside MUSHclient.
On a BTSpeak it speaks and brailles through the device; on any other Linux
box it runs in a terminal (Orca reads it).

## BTSpeak setup

    git clone https://github.com/shuteye4220/AlterAeonBtSpeakClient ~/alteraeon
    cd ~/alteraeon
    ./install.sh

That's all. The installer sets up Python, writes `config.json`, downloads
MUSH-Z's scripts from the Mush-Z server into `mushz` and its sound pack
(about 600 MB) onto the SD card as `/media/sdcard/part1/alteraeon-sounds`,
and adds "Alter Aeon" to the User Menu. A fresh MUSH-Z starts with default
settings; set up macros and options in the game as usual, or bring your
Windows ones across (next section).

If the download is interrupted, `./run.sh --update` picks up where it stopped.
Sounds you already copied to the card are checked rather than downloaded again.
`SKIP_DOWNLOAD=1 ./install.sh` skips the download.

## Bringing your Windows MUSH-Z settings across (optional)

If you already play with MUSH-Z on Windows, you can keep your macros, filters,
character list, volumes and other options. Everything MUSH-Z needs otherwise
comes from the Mush-Z server, so only a handful of small files need copying.

What to copy, from your Windows MUSH-Z folder into `~/alteraeon/mushz` on the
BTSpeak, keeping the same folder structure:

| From the Windows MUSH-Z folder | Holds |
|---|---|
| `worlds\alteraeon\alter_aeon.mcl` | The world file |
| `worlds\alteraeon\settings\` (whole folder) | MUSH-Z settings, macros, filters, character list, counters |
| `worlds\plugins\state\` (whole folder) | Saved plugin settings such as volume and channel history |
| `update_exclude.lst` | Only if you listed files there that you don't want updated |

Copy the world file and the `state` folder together: the saved plugin
settings are matched to the world file's ID. The Windows-only plugins your
world file mentions (speech, Winamp and the like) are skipped automatically.
The sounds folder isn't needed; the installer downloads the sounds.

When to copy: after `git clone` (cloning needs an empty `~/alteraeon`) and
before `./install.sh`. You can also copy them later, with Alter Aeon closed:
MUSH-Z saves its settings when it quits and would write over the copies.

One way to copy, from PowerShell on Windows, inside your MUSH-Z folder
(replace `BTSPEAK` with the BTSpeak's address, e.g. `192.168.1.50`):

    ssh pi@BTSPEAK "mkdir -p ~/alteraeon/mushz/worlds/alteraeon ~/alteraeon/mushz/worlds/plugins"
    scp worlds\alteraeon\alter_aeon.mcl pi@BTSPEAK:alteraeon/mushz/worlds/alteraeon/
    scp -r worlds\alteraeon\settings pi@BTSPEAK:alteraeon/mushz/worlds/alteraeon/
    scp -r worlds\plugins\state pi@BTSPEAK:alteraeon/mushz/worlds/plugins/

Copying the whole MUSH-Z folder in as `~/alteraeon/mushz` works too (leave
the sounds out to save space). The installer then uses it as it is and only
downloads what's missing or newer.

## Keys on the BTSpeak

| Key | Does |
|---|---|
| Enter | Send the line |
| Z-chord | Quit (asks first) |
| Dot-1 / dot-4 chords, nav keys | Previous / next line of game output |
| Dots 1-2-3 / 4-5-6 chords | First / last line of output |
| C-chord | Read the output line under review |
| Dot-3 / dot-6 chords, 3-6 chord | Previous / next / current character of that line |
| Dot-2 / dot-5 chords, 2-5 chord | Previous / next / current word of that line |
| 7-chord / 8-chord | Older / newer typed commands |
| Letter with dot 8 | MUSH-Z's Alt+letter keys (H hit points, M mana, I/J/K/L walk...) |
| F-keys on a QWERTY keyboard | MUSH-Z's F-key macros, Shift/Ctrl/Alt as on Windows |
| M-chord | Alter Aeon menu: every MUSH-Z key command by name, volume, sound updates, reconnect, quit |

The character and word keys review the game output while the input line is
empty; once you've typed something they move through what you typed instead.
New game text is spoken as it arrives. While you review older lines, new
lines are kept quiet (sounds still play); End or Enter goes back to live.
Typing a command cuts off any speech still queued.

## On a Linux PC

    python3 -m venv venv && source venv/bin/activate
    pip install -r requirements.txt
    ./run.sh --ui console

`/quit` exits, `/connect` reconnects, `/update` checks for sound updates.
MUSH-Z downloads into `mushz` next to `run.sh` on first start; Windows
settings can be brought across the same way as on the BTSpeak.

## config.json

    {
      "mushz_dir": "/home/pi/alteraeon/mushz",
      "sounds_dir": "/media/sdcard/part1/alteraeon-sounds",
      "audio_buffer": 2048
    }

`sounds_dir` redirects MUSH-Z's `worlds/alteraeon/sounds` without changing any
scripts. On each start, new and changed MUSH-Z files are fetched from
www.mush-z.com over HTTPS, the same way the Windows launcher does, using its
`update_manifest.lst` and `update_exclude.lst`. Set `"update_on_start": false`
to only update from the menu. Raise `audio_buffer` to 4096 if sound crackles.

Log file: `aaclient.log` next to `run.sh`. Script errors are also announced.

## What's left out, and safety

Windows-only plugins are skipped: SAPI/NVDA/JAWS speech, Winamp, and
MUSHclient's window/notepad helpers. Scripts may only write inside the MUSH-Z
and sounds folders and cannot run programs. Game sound downloads are limited to
alteraeon.com, updates to www.mush-z.com, and every updated file is checked against the server's hash
before it replaces anything.
