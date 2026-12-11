# Deezer Premium Lite

A small Linux desktop player for Deezer, written in Python with a GTK3 window. You log in with the session cookie from your own Deezer account, search for songs, open your playlists, and play them. It is an unofficial client and has no connection to Deezer.

## What you need

- Linux with Python 3
- GTK3 and its Python bindings (`python3-gi`, `gir1.2-gtk-3.0` on Debian and Ubuntu)
- `mpv`, which plays the audio
- The Python package in `requirements.txt` (`pycryptodomex`)
- A Deezer account

## Install

The included script detects apt, dnf or pacman, installs the dependencies above, and adds a launcher to your application menu:

```
./install.sh
```

To do it by hand, install the system packages with your package manager and then run:

```
pip3 install -r requirements.txt
```

## Run

```
python3 main.py
```

On the first run the app asks for your ARL cookie. To find it, log in at deezer.com, open the browser developer tools (F12), go to Application, then Cookies, and copy the value of `arl`. Paste it into the dialog and press OK. The cookie is saved in `options.txt` next to `main.py`, so you only do this once. If the cookie expires, delete the line that starts with `arl=` from `options.txt` and start the app again to enter a new one.

Treat `options.txt` like a password, because it holds the cookie. Anyone who has it can use your Deezer account. The app makes the file readable by your user only, and it is listed in `.gitignore`, so keep it out of any repository or zip you share.

If you used an older version, the first start moves the values from `arl.txt`, `theme.txt` and `volume.txt` into `options.txt` and then deletes those three files.

## Flags

| Flag | What it does |
|------|--------------|
| `--debug` | Prints detailed progress messages to the terminal. Use it when something fails and you want to report the output. |
| `--quality-selector` | Adds a Quality drop-down to the playback bar with MP3_128, MP3_320 and FLAC. Without this flag the app asks for MP3_128. |

Flags can be combined:

```
python3 main.py --debug --quality-selector
```

The status line shows which formats your account can use after login. If the format you pick is not available, the app tries the others. Crashes print a Python stack trace for every thread, because the crash handler is always on.

## The window

The window has two tabs, a playback bar, and a status line.

### Search tab

- Type a song, artist or album into the box and press Enter or click Search. Results appear in a table with Title, Artist, Album and Duration.
- Double-click a result to play it.
- Select a result and click Add to Playlist. A dialog lists your Deezer playlists. Choose one and press OK to add the song.

### Playlists tab

- The list shows your playlists with their track counts.
- Refresh reloads the list from Deezer.
- New playlist asks for a name and creates an empty private playlist on your account.
- The filter box above the list narrows it by name as you type.
- Click a playlist to open a window with its tracks. In that window:
  - The play button plays the whole playlist in order.
  - Shuffle plays it in random order.
  - Double-clicking a track plays only that track.

### Theme button

The button in the top right corner of the window switches between dark and light mode. The app starts in dark mode. Your choice is saved in `options.txt` and used the next time you open the app.

### Playback bar

From left to right:

| Control | What it does |
|---------|--------------|
| Play / Pause | Starts the selected track, pauses, or resumes. |
| Stop | Stops playback. Also cancels a song or playlist that is still loading. |
| Skip | Plays the next song in the queue. With no queue, plays the next search result. At the end of the queue it starts over only if Repeat is set to playlist. |
| Repeat | Cycles through three states, described below. |
| Quality | Only shown with `--quality-selector`. |
| Queue | A list icon that appears while a playlist is playing. Opens the queue window. |
| Volume | The speaker button opens a vertical slider from 0 to 100. The volume carries over to the next track and is saved, so it is the same the next time you start the app. |
| Seek bar | Shows progress. Click or drag and release to jump to a point in the song. The time elapsed is on the left and the track length on the right. |

#### Repeat button

| Look | Meaning |
|------|---------|
| Faded repeat arrows, plain button | Repeat is off. |
| Highlighted single-track repeat icon | Repeat the current track. |
| Highlighted repeat arrows | Repeat the playlist. If no playlist is playing, repeat the current track. |

Hover over the button to see a description of the current state. The setting is saved and restored the next time you start the app.

### Queue window

Click the queue button during playlist playback to open it. It lists the tracks in the order they will play, with a marker next to the current one. The filter box at the top matches title, artist and album. Double-click a track to jump to it.

If shuffle was used, the queue shows the shuffled order, and repeat playlist reshuffles each time it starts over.

### Status line and now playing

The status line at the bottom left reports what the app is doing: logging in, searching, loading, errors, and the current repeat mode. The bottom right shows the artist and title of the playing track.

### Error dialog

Errors open a dialog with the message. The text is selectable, and a Copy to Clipboard button puts it on the clipboard so you can paste it into a report.

## How it works

1. Login. The app sends your ARL cookie to Deezer's web gateway and receives a session, API tokens and your account options. The options decide which audio formats are available.
2. Search and playlists. Searches, playlist lists, playlist contents, playlist creation and adding songs all use the same gateway that the Deezer website uses. This API is not documented or supported, so any of it can change without notice.
3. Playing a track. The app asks the gateway for a stream URL and a track token, then downloads the audio. Deezer encrypts every third 2048-byte block of the file, so the app decrypts those blocks with a Blowfish key derived from the track ID.
4. Audio output. The decrypted data is piped into an `mpv` process. The app talks to `mpv` through a local socket in `/tmp` to pause, resume, seek and change the volume, and to read the playback position.
5. Autoplay. When the download finishes, the app closes `mpv`'s input. `mpv` plays what it has buffered and exits, and that exit is the signal that the song is over. The app then plays the next queue entry, repeats the track, or stops, depending on the repeat setting. If the download is cut short or `mpv` cannot play the data, the song counts as failed and the app skips to the next one. Pausing and seeking never trigger a track change, because the app does not guess from the playback position.
6. Threads. Network requests run on background threads. Window updates always happen on the main GTK thread, which is what keeps the interface from freezing or crashing.

## Files

| File | Purpose |
|------|---------|
| `main.py` | The whole application. |
| `options.txt` | Your saved settings, one `key=value` per line: `arl` (the cookie), `theme` (`dark` or `light`) and `volume` (0 to 100) and `repeat` (`off`, `single` or `playlist`). The app creates it on the first start with `volume=100` and `repeat=off`. |
| `install.sh` | Installs dependencies and adds a launcher. |
| `requirements.txt` | Python dependencies. |
| `test_api.py` | Logs in and runs a few API calls without opening the window. |
| `LICENSE` | MIT license. |

## Troubleshooting

- GTK errors at startup: install the GTK3 Python bindings listed above.
- "mpv not found in PATH": install `mpv`.
- "ARL found but invalid": the cookie has expired. Delete the `arl=` line from `options.txt` and enter a new one.
- A song will not play: run `python3 main.py --debug` and look at the output. Some tracks are not available in your country or on your account. The app skips a track that fails to load when it is playing from a queue.
- Dark mode does not apply: the app forces the Adwaita theme, so check that GTK3 and its themes are installed.
- Stale `mpv` processes: the app only stops the `mpv` processes it started. If one is left over after a crash, it will have `mpv-ipc` in its command line.

## Notes

This project uses a private Deezer interface and your account cookie. Using it may go against Deezer's terms of service, and it can stop working whenever Deezer changes its site. You are responsible for how you use it.

## License

MIT. See `LICENSE`.
