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
settings; set up macros and options in the game as usual.

To keep your Windows settings instead, copy your MUSH-Z folder in as `mushz`
before running the installer (the sounds folder can be left out). Its world
file, settings and macros are used, and only missing files are downloaded.

If the download is interrupted, `./run.sh --update` picks up where it stopped.
Sounds you already copied to the card are checked rather than downloaded again.
`SKIP_DOWNLOAD=1 ./install.sh` skips the download.

## Keys on the BTSpeak

| Key | Does |
|---|---|
| Enter | Send the line |
| Z-chord | Quit (asks first) |
| Dot-1 / dot-4 chords, nav keys | Previous / next line of game output |
| Dots 1-2-3 / 4-5-6 chords | First / last line of output |
| C-chord | Read the output line under review |
| 7-chord / 8-chord | Older / newer typed commands |
| Letter with dot 8 | MUSH-Z's Alt+letter keys (H hit points, M mana, I/J/K/L walk...) |
| F-keys on a QWERTY keyboard | MUSH-Z's F-key macros, Shift/Ctrl/Alt as on Windows |
| M-chord | Alter Aeon menu: every MUSH-Z key command by name, volume, sound updates, reconnect, quit |

New game text is spoken as it arrives. While you review older lines, new
lines are kept quiet (sounds still play); End or Enter goes back to live.
Typing a command cuts off any speech still queued.

## On a Linux PC

    python3 -m venv venv && source venv/bin/activate
    pip install -r requirements.txt
    ./run.sh --ui console

`/quit` exits, `/connect` reconnects, `/update` checks for sound updates.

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

Log file: `~/.local/state/aaclient/aaclient.log`. Script errors are also announced.

## What's left out, and safety

Windows-only plugins are skipped: SAPI/NVDA/JAWS speech, Winamp, and
MUSHclient's window/notepad helpers. Scripts may only write inside the MUSH-Z
and sounds folders and cannot run programs. Game sound downloads are limited to
alteraeon.com, updates to www.mush-z.com, and every updated file is checked against the server's hash
before it replaces anything.
