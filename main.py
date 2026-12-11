#!/usr/bin/env python3
"""
Deezer Lite - Linux Desktop Player
Uses Deezer's private gateway API with ARL cookie for full premium streaming.
Properly decrypts BF_CBC_STRIPE audio and supports seeking.
"""

import os
import sys
import faulthandler
faulthandler.enable()  # print the Python stack of every thread on a segfault
import json
import hashlib
import struct
import subprocess
import bisect
import re
import threading
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode, quote
from http.client import HTTPSConnection
import ssl

APP_NAME = "Deezer Lite"
APP_VERSION = "1.1"

if "--version" in sys.argv:
    print(f"{APP_NAME} {APP_VERSION}")
    sys.exit(0)

try:
    from Crypto.Cipher import Blowfish
    from Crypto.Util.Padding import unpad
except ImportError:
    try:
        from Cryptodome.Cipher import Blowfish
        from Cryptodome.Util.Padding import unpad
    except ImportError:
        print("Error: pycryptodomex not found. Install with: pip3 install pycryptodomex")
        sys.exit(1)

# A GTK_THEME environment variable would override the in-app theme switch
os.environ.pop("GTK_THEME", None)

# Try to import GTK for GUI
try:
    import gi
    gi.require_version('Gtk', '3.0')
    from gi.repository import Gtk, Gdk, GLib, GObject
    # Set application name for proper icon in GNOME system
    GLib.set_prgname("deezer-lite")
    HAS_GTK = True
except (ImportError, ValueError):
    HAS_GTK = False

PLAYLISTS_FILE = Path(__file__).parent / "playlists.json"
OPTIONS_FILE = Path(__file__).parent / "options.txt"  # saved settings, one "key=value" per line
# Files used by older versions: arl.txt (the cookie), theme.txt, volume.txt
_OLD_OPTION_FILES = {"arl": "arl.txt", "theme": "theme.txt", "volume": "volume.txt"}
BF_SECRET = b"g4el58wc0zvf9na1"  # Deezer's Blowfish secret key
STRIPE_SIZE = 2048  # Every 3rd stripe is encrypted
IV = b"\x00\x01\x02\x03\x04\x05\x06\x07"


# Global debug setup
import sys
DEBUG_MODE = '--debug' in sys.argv

def debug_print(*args, **kwargs):
    """Only print if debug mode is enabled"""
    if DEBUG_MODE:
        print(*args, **kwargs)


def _write_options(options):
    """Write the options file in one step, readable by the owner only (it holds the ARL cookie)"""
    text = "".join(f"{key}={value}\n" for key, value in options.items())
    tmp = OPTIONS_FILE.with_name(OPTIONS_FILE.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, OPTIONS_FILE)


def load_options():
    """Return the saved options as a dict. On the first run after an update, the
    values from the old arl.txt, theme.txt and volume.txt are moved into options.txt."""
    if not OPTIONS_FILE.exists():
        options = {}
        for key, name in _OLD_OPTION_FILES.items():
            try:
                value = (OPTIONS_FILE.parent / name).read_text().strip()
            except OSError:
                continue
            if value:
                options[key] = value
        if not options:
            return {}
        try:
            _write_options(options)
            if load_options() != options:
                raise OSError("options.txt does not match what was written")
            for name in _OLD_OPTION_FILES.values():   # only after options.txt is confirmed
                try:
                    (OPTIONS_FILE.parent / name).unlink()
                except OSError:
                    pass
            debug_print("DEBUG moved old settings files into options.txt")
        except OSError as e:
            debug_print(f"DEBUG could not migrate old settings files: {e}")
        return options
    
    options = {}
    try:
        for line in OPTIONS_FILE.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() and not key.strip().startswith("#"):
                options[key.strip()] = value.strip()
    except OSError:
        pass
    return options


DEFAULT_OPTIONS = {"volume": "100", "repeat": "off"}


def ensure_default_options():
    """Make sure options.txt exists and holds every default, so the file is there from the first start"""
    options = load_options()
    missing = {k: v for k, v in DEFAULT_OPTIONS.items() if k not in options}
    if missing:
        options.update(missing)
        try:
            _write_options(options)
        except OSError as e:
            debug_print(f"DEBUG could not create options.txt: {e}")


def get_option(key, default=None):
    """Read one saved option"""
    return load_options().get(key, default)


def set_option(key, value):
    """Save one option, keeping the others"""
    options = load_options()
    options[key] = str(value)
    try:
        _write_options(options)
    except OSError as e:
        debug_print(f"DEBUG could not save option {key}: {e}")

class DeezerAPI:
    """Deezer private API client using ARL authentication"""
    
    def __init__(self, arl):
        self.arl = arl.strip()
        self.api_token = ""
        self.license_token = ""
        self.country = ""
        self.available_formats = ["MP3_128"]
        self.loved_tracks_id = ""   # id of the "Liked Songs" playlist, which is edited differently
        self.session_id = None
        self.ctx = ssl.create_default_context()
        
    def _make_request(self, method, payload=None, use_api_token=True):
        """Make a request to Deezer's gw-light API"""
        params = {
            'method': method,
            'input': '3',
            'api_version': '1.0',
            'api_token': self.api_token if use_api_token else '',
        }
        
        url = f"https://www.deezer.com/ajax/gw-light.php?{urlencode(params)}"
        
        headers = {
            'Cookie': f'arl={self.arl}',
            'Content-Type': 'application/json',
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
            'Origin': 'https://www.deezer.com',
            'Referer': 'https://www.deezer.com/',
        }
        
        if self.session_id:
            headers['Cookie'] += f'; sid={self.session_id}'
        
        data = json.dumps(payload or {}).encode('utf-8')
        
        req = Request(url, data=data, headers=headers, method='POST')
        
        try:
            with urlopen(req, context=self.ctx, timeout=30) as resp:
                result = json.loads(resp.read().decode('utf-8'))
                
                # Get session ID from cookies if not set
                if not self.session_id and 'Set-Cookie' in resp.headers:
                    for cookie in resp.headers.get_all('Set-Cookie') or []:
                        if cookie.startswith('sid='):
                            self.session_id = cookie.split(';')[0].split('=')[1]
                
                if result.get('error'):
                    err = result['error']
                    raise Exception(f"API Error: {list(err.values())[0]}")
                
                return result.get('results', {})
        except Exception as e:
            raise Exception(f"Request failed for {method}: {e}")
    
    def init(self):
        """Initialize session and get tokens"""
        # Get session first
        ping_result = self._make_request('deezer.ping', {}, use_api_token=False)
        self.session_id = ping_result.get('SESSION')
        
        # Get user data and tokens
        user_data = self._make_request('deezer.getUserData', {}, use_api_token=False)
        
        self.api_token = user_data.get('checkForm', '')
        self.country = user_data.get('COUNTRY', '')
        
        options = user_data.get('USER', {}).get('OPTIONS', {})
        self.license_token = options.get('license_token', '')
        self.loved_tracks_id = str(user_data.get('USER', {}).get('LOVEDTRACKS_ID') or '')
        
        # Determine available formats based on subscription
        self.available_formats = ['MP3_128']
        if options.get('web_hq'):
            self.available_formats.append('MP3_320')
        if options.get('web_lossless'):
            self.available_formats.extend(['FLAC', 'FLAC_24'])
        
        return user_data
    
    def search(self, query, limit=25):
        """Search for tracks"""
        result = self._make_request('search.music', {
            'query': query,
            'start': 0,
            'nb': limit,
            'filter': 'ALL',
            'output': 'TRACK'
        })
        
        tracks = []
        for data in result.get('data', []):
            tracks.append({
                'id': str(data.get('SNG_ID', '')),
                'title': data.get('SNG_TITLE', ''),
                'artist': data.get('ART_NAME', ''),
                'album': data.get('ALB_TITLE', ''),
                'duration': int(data.get('DURATION', 0)),
                'thumbnail': f"https://api.deezer.com/album/{data.get('ALB_ID', '')}/image",
            })
        return tracks
    
    def get_track_info(self, track_id):
        """Get detailed track information"""
        result = self._make_request('deezer.pageTrack', {'sng_id': int(track_id)})
        data = result.get('DATA', {})
        if 'FALLBACK' in data:
            data = data['FALLBACK']
        return data
    
    def get_user_playlists(self):
        """Get all playlists from user's Deezer account using deezer.userMenu API"""
        # Based on dzr source: uses deezer.userMenu with empty payload
        result = self._make_request('deezer.userMenu', {})
        
        playlists = []
        
        # Parse response structure: .results.PLAYLISTS.data[]
        data = result.get('DATA', result)  # Handle nested or direct response
        results = data.get('results', data)
        playlists_data = results.get('PLAYLISTS', {}).get('data', [])
        
        for playlist_data in playlists_data:
            if not isinstance(playlist_data, dict):
                continue
            
            # Include all playlists including "Liked Songs" (don't filter TYPE)
            playlist_id = playlist_data.get('PLAYLIST_ID')
            if not playlist_id:
                continue
            
            playlists.append({
                'id': str(playlist_id),
                'name': playlist_data.get('TITLE', 'Unknown'),
                'description': '',
                'nb_songs': playlist_data.get('NB_SONG', 0),
                'picture': playlist_data.get('PICTURE', ''),
                'is_favorites': False
            })
        
        return playlists
    
    def get_playlist_tracks(self, playlist_id):
        """Get all tracks in a playlist"""
        # Based on dzr source: uses playlist_id, start, nb parameters
        result = self._make_request('playlist.getSongs', {
            'playlist_id': str(playlist_id),  # Note: string, not int
            'start': 0,
            'nb': 10000  # Get up to 10000 songs (dzr uses this)
        })
        
        debug_print(f"DEBUG playlist.getSongs raw result type: {type(result)}")
        debug_print(f"DEBUG playlist.getSongs raw result: {str(result)[:300]}")
        
        # Handle case where result is already the data list or has different structure
        if isinstance(result, list):
            print("DEBUG result is already a list!")
            data_list = result
        elif isinstance(result, dict):
            debug_print(f"DEBUG result is dict with keys: {result.keys()}")
            # Try different possible structures
            if 'data' in result:
                data_list = result['data']
            elif 'DATA' in result:
                data_list = result['DATA']
            else:
                # Maybe the whole result IS the data
                data_list = result.get('data', [])
        else:
            data_list = []
        
        tracks = []
        
        debug_print(f"DEBUG extracted data_list with {len(data_list) if isinstance(data_list, list) else 'unknown'} items")
        
        for position, track_data in enumerate(data_list):   # position = place in the playlist
            if not isinstance(track_data, dict):
                continue
            
            # ARTISTS can be a list directly or {'data': [...]} structure
            artists_raw = track_data.get('ARTISTS', [])
            if isinstance(artists_raw, dict):
                artists_list = artists_raw.get('data', [])
            else:
                artists_list = artists_raw
            artist_names = ', '.join([a.get('ART_NAME', a.get('NAME', '')) for a in artists_list if isinstance(a, dict)])
            
            # DURATION might be string or int, convert to int
            duration_raw = track_data.get('DURATION', 0)
            try:
                duration = int(duration_raw) if duration_raw else 0
            except (ValueError, TypeError):
                duration = 0
            
            tracks.append({
                'id': str(track_data.get('SNG_ID', '')),
                'title': track_data.get('SNG_TITLE', 'Unknown'),
                'artist': artist_names or track_data.get('ART_NAME', 'Unknown'),
                'album': track_data.get('ALB_TITLE', 'Unknown'),
                'duration': duration,  # Now guaranteed to be int
                'rank': track_data.get('RANK', 0),
                'position': position,   # needed to remove this exact entry (a song can be in twice)
            })
        
        # Sort by rank if available
        tracks.sort(key=lambda x: x.get('rank', 0))
        return tracks
    
    def add_track_to_playlist(self, playlist_id, track_id):
        """Add a track to a playlist on Deezer servers"""
        self._make_request('playlist.addSongs', {
            'playlist_id': str(playlist_id),
            'songs': [[int(track_id), 0]],
            'offset': -1  # Add to end
        })
        return True
    
    def remove_tracks_from_playlist(self, playlist_id, tracks):
        """Remove tracks from a playlist on Deezer servers.
        tracks is a list of (track_id, position) pairs, positions as get_playlist_tracks reports them."""
        if not tracks:
            return True
        if self.loved_tracks_id and str(playlist_id) == self.loved_tracks_id:
            # "Liked Songs" is not a normal playlist: tracks are un-liked instead
            for track_id, _ in tracks:
                self._make_request('favorite_song.remove', {'SNG_ID': int(track_id)})
            return True
        self._make_request('playlist.deleteSongs', {
            'playlist_id': str(playlist_id),
            'songs': [[int(track_id), int(position)] for track_id, position in tracks],
        })
        return True
    
    def create_playlist(self, title):
        """Create an empty private playlist and return its ID"""
        return self._make_request('playlist.create', {
            'title': title,
            'description': '',
            'status': 1,  # 1 = private
            'songs': []
        })
    
    def get_track_url(self, track_id, format_pref=None):
        """Get the streaming URL for a track with proper decryption info"""
        debug_print(f"DEBUG get_track_url: track_id={track_id}, format_pref={format_pref}")
        
        # Get track token first using song.getListData (like dzr does)
        # This returns more complete data including FALLBACK tokens
        track_data = self._make_request('song.getListData', {
            'sng_ids': [int(track_id)]
        })
        
        debug_print(f"DEBUG song.getListData result keys: {list(track_data.keys())}")
        
        # Extract from the data array (dzr uses .results.data[])
        if 'data' in track_data and len(track_data['data']) > 0:
            track_item = track_data['data'][0]
            debug_print(f"DEBUG track_item keys: {list(track_item.keys())}")
            
            # Try FALLBACK.TRACK_TOKEN first, then regular TRACK_TOKEN (like dzr)
            track_token = ''
            if 'FALLBACK' in track_item:
                debug_print(f"DEBUG FALLBACK field exists, type={type(track_item['FALLBACK'])}")
                if isinstance(track_item['FALLBACK'], dict):
                    debug_print(f"DEBUG FALLBACK keys: {list(track_item['FALLBACK'].keys())}")
                    if 'TRACK_TOKEN' in track_item['FALLBACK']:
                        track_token = track_item['FALLBACK']['TRACK_TOKEN']
                        debug_print(f"DEBUG using FALLBACK.TRACK_TOKEN")
                    else:
                        debug_print(f"DEBUG FALLBACK exists but no TRACK_TOKEN inside")
                else:
                    debug_print(f"DEBUG FALLBACK is not a dict: {track_item['FALLBACK']}")
            
            if not track_token and 'TRACK_TOKEN' in track_item:
                track_token = track_item['TRACK_TOKEN']
                debug_print(f"DEBUG using regular TRACK_TOKEN")
        else:
            raise Exception("No track data returned from song.getListData")
        
        if not track_token:
            raise Exception("No TRACK_TOKEN - track may not be available")
        
        debug_print(f"DEBUG got track_token: {track_token[:20]}...")
        
        # Check what formats are available for this track
        # We'll try to get format info from the track data
        available_track_formats = []
        if 'FORMATS' in track_data:
            available_track_formats = track_data['FORMATS']
            debug_print(f"DEBUG track has FORMATS field: {available_track_formats}")
        
        # Determine best format available - try more formats like Morphe does
        formats_to_try = []
        
        # Always try the preferred format first if available
        if format_pref:
            formats_to_try.append(format_pref)
        
        # Add fallback formats in order of preference (like Morphe)
        fallback_formats = ['MP3_128', 'MP3_256', 'MP3_320', 'FLAC', 'FLAC_24', 'MP4_RA1']
        for fmt in fallback_formats:
            if fmt not in formats_to_try:  # Avoid duplicates
                formats_to_try.append(fmt)
        
        # Filter to only formats that might be available (but try them all as fallbacks)
        debug_print(f"DEBUG will try formats in order: {formats_to_try}")
        
        # Request stream URL
        payload = {
            'license_token': self.license_token,
            'media': [{
                'type': 'FULL',
                'formats': [{'cipher': 'BF_CBC_STRIPE', 'format': 'MP3_128'}]
            }],
            'track_tokens': [track_token]
        }
        
        debug_print(f"DEBUG formats_to_try: {formats_to_try}")
        
        # Try each format until one works
        for fmt in formats_to_try:
            payload['media'][0]['formats'][0]['format'] = fmt
            debug_print(f"DEBUG trying format: {fmt}")
            
            url = "https://media.deezer.com/v1/get_url"
            headers = {
                'Content-Type': 'application/json',
                'Cookie': f'arl={self.arl}',
                'Origin': 'https://www.deezer.com',
                'Referer': 'https://www.deezer.com/',
            }
            
            data = json.dumps(payload).encode('utf-8')
            req = Request(url, data=data, headers=headers, method='POST')
            
            try:
                with urlopen(req, context=self.ctx, timeout=30) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                    debug_print(f"DEBUG get_url response keys: {list(result.keys())}")
                    
                    # Check for errors first
                    if 'data' in result and len(result['data']) > 0:
                        data_item = result['data'][0]
                        debug_print(f"DEBUG data[0] keys: {list(data_item.keys())}")
                        
                        # Check if there's an error
                        if 'errors' in data_item:
                            errors = data_item['errors']
                            debug_print(f"DEBUG API returned {len(errors)} error(s):")
                            for err in errors:
                                print(f"  - Code {err.get('code')}: {err.get('message')}")
                            
                            # Error code 2002 = insufficient rights
                            if any(e.get('code') == 2002 for e in errors):
                                raise Exception(f"Track requires higher subscription tier or format not available: {errors[0].get('message')}")
                        
                        if 'media' in data_item:
                            media_list = data_item['media']
                            debug_print(f"DEBUG media_list length: {len(media_list)}")
                            
                            if len(media_list) > 0:
                                media_item = media_list[0]
                                debug_print(f"DEBUG media[0] keys: {list(media_item.keys())}")
                                
                                if 'sources' in media_item and len(media_item['sources']) > 0:
                                    source_url = media_item['sources'][0]['url']
                                    debug_print(f"DEBUG got source_url FULL: {source_url}")
                                    
                                    # Extract the actual media track ID from the URL for proper decryption
                                    import re
                                    # URL pattern: /media/X/Y/a/b/c/TRACK_ID/filename.mp3
                                    media_id_match = re.search(r'/media/\d+/\d+/[a-f0-9]/[a-f0-9]/[a-f0-9]/(\d+)/', source_url)
                                    debug_print(f"DEBUG regex match result: {media_id_match}")
                                    
                                    if media_id_match:
                                        actual_media_id = media_id_match.group(1)
                                        debug_print(f"DEBUG extracted actual media ID from URL: {actual_media_id} (original track_id was {track_id})")
                                        decrypt_track_id = actual_media_id
                                    else:
                                        debug_print(f"DEBUG could not extract media ID from URL, using original track_id")
                                        decrypt_track_id = track_id
                                    
                                    # Generate decryption key using the extracted media ID
                                    bf_key = self._get_blowfish_key(decrypt_track_id)
                                    debug_print(f"DEBUG generated bf_key using decrypt_track_id: {decrypt_track_id}")
                                    
                                    return {
                                        'url': source_url,
                                        'format': fmt,
                                        'bf_key': bf_key,
                                        'track_token': track_token,
                                        'title': track_item.get('SNG_TITLE', 'Unknown Title'),
                                        'artist': track_item.get('ART_NAME', 'Unknown Artist'),
                                        'album': track_item.get('ALB_TITLE', ''),
                                        'duration': int(track_item.get('DURATION') or 0),
                                    }
                                else:
                                    debug_print(f"DEBUG no sources in media[0]")
                                    debug_print(f"DEBUG media[0] content: {media_item}")
                            else:
                                debug_print(f"DEBUG empty media list")
                                debug_print(f"DEBUG data[0] full content: {data_item}")
                        else:
                            debug_print(f"DEBUG no 'media' key in data[0]")
                            debug_print(f"DEBUG data[0] full content: {data_item}")
                    else:
                        debug_print(f"DEBUG no 'data' or empty data")
                        debug_print(f"DEBUG full response: {result}")
            except Exception as e:
                debug_print(f"DEBUG format {fmt} failed: {e}")
                continue
        
        raise Exception(f"No stream URL available for this track. Tried formats: {formats_to_try}. "
                       f"This usually means your account tier doesn't include streaming for these tracks, "
                       f"or the tracks are region-locked. Error code 2002 = insufficient rights.")
    
    # ---- Lyrics -------------------------------------------------------------
    
    _LRC_STAMP = re.compile(r'\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]')
    
    @classmethod
    def _parse_lrc(cls, text):
        """Parse synced (LRC) lyrics into a sorted list of (seconds, line).
        Handles several stamps on one line and skips [ar:...] / [ti:...] tags."""
        entries = []
        for raw in text.splitlines():
            stamps = list(cls._LRC_STAMP.finditer(raw))
            if not stamps:
                continue   # metadata tag or junk
            line = cls._LRC_STAMP.sub('', raw).strip()
            for m in stamps:
                frac = m.group(3) or '0'
                seconds = int(m.group(1)) * 60 + int(m.group(2)) + int(frac) / (10 ** len(frac))
                entries.append((seconds, line))
        entries.sort(key=lambda e: e[0])
        return cls._tidy_synced(entries)
    
    @staticmethod
    def _tidy_synced(entries):
        """Drop leading blank lines and collapse runs of blank lines (instrumental gaps)"""
        tidy = []
        for seconds, line in entries:
            if not line and (not tidy or not tidy[-1][1]):
                continue
            tidy.append((seconds, line))
        return tidy
    
    @staticmethod
    def _synced_to_text(synced):
        return "\n".join(line for _, line in synced).strip()
    
    @staticmethod
    def _http_get_json(url, timeout=10):
        """GET a JSON document from a public lyrics service"""
        req = Request(url, headers={
            'User-Agent': f'DeezerLite/{APP_VERSION} (Linux desktop player)',
            'Accept': 'application/json',
        })
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    
    def _lyrics_from_deezer(self, track_id, **_):
        """Deezer's own lyrics for the track (same account that streams it).
        Returns (plain_text, synced_lines); either may be empty."""
        result = self._make_request('song.getLyrics', {'sng_id': int(track_id)})
        synced = []
        for entry in result.get('LYRICS_SYNC_JSON') or []:
            if not isinstance(entry, dict):
                continue
            try:
                synced.append((int(entry['milliseconds']) / 1000.0, (entry.get('line') or '').strip()))
            except (KeyError, TypeError, ValueError):
                continue
        synced = self._tidy_synced(sorted(synced, key=lambda e: e[0]))
        text = (result.get('LYRICS_TEXT') or '').strip() or self._synced_to_text(synced)
        return text, synced
    
    def _lyrics_from_lrclib(self, title, artist, album='', duration=0, **_):
        """LRCLIB: free, open lyrics database. Returns (plain_text, synced_lines)."""
        params = {'track_name': title, 'artist_name': artist}
        if album:
            params['album_name'] = album
        if duration:
            params['duration'] = int(duration)
        entry = None
        try:
            entry = self._http_get_json(f"https://lrclib.net/api/get?{urlencode(params)}")
        except Exception as e:
            debug_print(f"DEBUG lrclib exact match failed: {e}")
        
        if not entry:   # no exact match, fall back to a fuzzy search
            hits = self._http_get_json(
                f"https://lrclib.net/api/search?{urlencode({'track_name': title, 'artist_name': artist})}")
            hits = [h for h in hits if isinstance(h, dict)]
            if duration:   # prefer results of about the same length
                close = [h for h in hits if abs((h.get('duration') or 0) - duration) <= 5]
                hits = close or hits
            # a result that has timings beats one that doesn't
            hits.sort(key=lambda h: not h.get('syncedLyrics'))
            entry = hits[0] if hits else None
        
        if not entry:
            return "", []
        if entry.get('instrumental'):
            return "♪ Instrumental ♪", []
        synced = self._parse_lrc(entry['syncedLyrics']) if entry.get('syncedLyrics') else []
        text = (entry.get('plainLyrics') or '').strip() or self._synced_to_text(synced)
        return text, synced
    
    def _lyrics_from_lyricsovh(self, title, artist, **_):
        """lyrics.ovh: simple public lyrics API (plain text only)"""
        data = self._http_get_json(f"https://api.lyrics.ovh/v1/{quote(artist, safe='')}/{quote(title, safe='')}")
        return (data.get('lyrics') or '').replace('\r\n', '\n').strip(), []
    
    def get_lyrics(self, track_id, title, artist, album='', duration=0):
        """Look the lyrics up and return (text, source_name, synced_lines).
        synced_lines is a list of (seconds, line), or [] when only plain text exists.
        Sources are tried in turn: the first one with timed lyrics wins; failing that, the
        first plain-text result is used. Returns (None, None, []) if nobody has the track."""
        sources = [   # (name, fetch function, can it return timed lyrics?)
            ("Deezer", self._lyrics_from_deezer, True),
            ("LRCLIB", self._lyrics_from_lrclib, True),
            ("lyrics.ovh", self._lyrics_from_lyricsovh, False),
        ]
        plain_fallback = None   # (text, source) of the first source that only had plain text
        for name, fetch, can_sync in sources:
            if plain_fallback and not can_sync:
                break   # nothing left that could do better than the plain text we have
            try:
                text, synced = fetch(track_id=track_id, title=title, artist=artist,
                                     album=album, duration=duration)
            except Exception as e:
                debug_print(f"DEBUG lyrics source {name} failed: {e}")
                continue
            if synced:
                return (text or self._synced_to_text(synced)), name, synced
            if text and plain_fallback is None:
                plain_fallback = (text, name)
        if plain_fallback:
            return plain_fallback[0], plain_fallback[1], []
        return None, None, []
    
    def _get_blowfish_key(self, track_id):
        """Generate the Blowfish decryption key for a track"""
        md5_id = hashlib.md5(str(track_id).encode()).hexdigest().encode('ascii')
        key = bytes([md5_id[i] ^ md5_id[i + 16] ^ BF_SECRET[i] for i in range(16)])
        return key


class DecryptingStream:
    """Streams one Deezer track, decrypts it on the fly and plays it through mpv.

    How the end of a track is detected:
      1. The download thread writes decrypted audio into mpv's stdin. When the
         download is complete it closes stdin, which tells mpv there is no more data.
      2. mpv plays what it has buffered and exits.
      3. A watcher thread sees mpv exit and calls track_finished_callback(stream, status).
         status is "finished" (whole track downloaded and played) or "error"
         (download cut short, or mpv could not play the data).
    Nothing here guesses from the playback position, so pausing, seeking and slow
    connections cannot cause a false or a missed track change.
    The callback runs on a background thread; the GUI must hand off to the GTK thread.
    """
    
    def __init__(self, url, bf_key, arl, track_finished_callback=None, volume=100):
        self.volume = volume
        self.url = url
        self.bf_key = bf_key
        self.arl = arl
        self.track_finished_callback = track_finished_callback
        self.process = None
        self.stopped = False            # set when the user (or the app) stops this stream
        self.download_complete = False  # the whole file was received
        self.download_error = None
        self._position = None           # latest time-pos reported by mpv (seconds)
        self._paused = False
        self._ended_reported = False
        
        import uuid
        self.instance_id = str(uuid.uuid4())[:8]
        self.ipc_socket = f"/tmp/mpv-ipc-{os.getpid()}-{self.instance_id}.sock"
    
    def start(self):
        """Start mpv and the three helper threads. Returns at once."""
        import shutil
        if not shutil.which('mpv'):
            raise Exception("mpv not found in PATH")
        
        mpv_cmd = [
            'mpv',
            '--no-video',
            '--force-media-title=Deezer',
            '--audio-device=auto',
            '--idle=no',                         # exit when the data ends
            '--cache=yes',
            '--demuxer-max-back-bytes=100MiB',   # keep played audio so seeking backwards works
            f'--volume={self.volume}',
            f'--input-ipc-server={self.ipc_socket}',
            '-'                                  # audio arrives on stdin
        ]
        debug_print(f"DEBUG mpv command: {' '.join(mpv_cmd)}")
        
        self.process = subprocess.Popen(
            mpv_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        
        threading.Thread(target=self._stream_and_decrypt, daemon=True).start()
        threading.Thread(target=self._read_mpv_events, daemon=True).start()
        threading.Thread(target=self._watch_for_end, daemon=True).start()
    
    # ---- talking to mpv ----------------------------------------------------
    
    def _send(self, command):
        """Send one command to mpv over its IPC socket. Returns True if it was sent."""
        if self.stopped or not self.process or self.process.poll() is not None:
            return False
        try:
            import socket
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            sock.connect(self.ipc_socket)
            sock.sendall((json.dumps({"command": command}) + "\n").encode())
            sock.close()
            return True
        except OSError as e:
            debug_print(f"DEBUG IPC command {command[0]} failed: {e}")
            return False
    
    def _read_mpv_events(self):
        """Keep the latest playback position and pause state, so reading them never blocks"""
        import socket
        sock = None
        deadline = time.time() + 5
        while not self.stopped and self.process.poll() is None and time.time() < deadline:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(self.ipc_socket)
                sock = s
                break
            except OSError:
                s.close()
                time.sleep(0.05)
        if sock is None:
            return
        try:
            sock.sendall(b'{"command": ["observe_property", 1, "time-pos"]}\n')
            sock.sendall(b'{"command": ["observe_property", 2, "pause"]}\n')
            for line in sock.makefile('r', errors='ignore'):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") != "property-change":
                    continue
                if event.get("name") == "time-pos":
                    data = event.get("data")
                    self._position = float(data) if data is not None else None
                elif event.get("name") == "pause":
                    self._paused = bool(event.get("data"))
        except OSError:
            pass  # mpv exited
        finally:
            try:
                sock.close()
            except OSError:
                pass
    
    def _watch_for_end(self):
        """Wait for mpv to exit, then report how the track ended"""
        returncode = self.process.wait()
        if self.stopped:
            return  # stopped on purpose, nothing to report
        if self.download_complete and returncode == 0:
            status = "finished"
        else:
            status = "error"
            debug_print(f"DEBUG track ended badly: mpv exit {returncode}, "
                        f"download_complete={self.download_complete}, error={self.download_error}")
        self._report_end(status)
    
    def _report_end(self, status):
        if self._ended_reported:
            return
        self._ended_reported = True
        try:
            os.unlink(self.ipc_socket)
        except OSError:
            pass
        if self.track_finished_callback:
            self.track_finished_callback(self, status)
    
    # ---- controls ----------------------------------------------------------
    
    def pause(self):
        self._paused = True
        return self._send(["set_property", "pause", True])
    
    def resume(self):
        self._paused = False
        return self._send(["set_property", "pause", False])
    
    def set_volume(self, volume):
        self.volume = volume
        return self._send(["set_property", "volume", volume])
    
    def seek(self, position_seconds):
        return self._send(["seek", position_seconds, "absolute"])
    
    def get_position(self):
        """Last position mpv reported, in seconds, or None. Never blocks."""
        return self._position
    
    def stop_playback(self):
        return self._send(["stop"])
    
    def stop(self):
        """Stop playback and shut mpv down. The end-of-track callback will not fire."""
        self.stopped = True
        if self.process:
            try:
                self.process.terminate()
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=1)
            except Exception as e:
                debug_print(f"DEBUG error stopping mpv: {e}")
        try:
            os.unlink(self.ipc_socket)
        except OSError:
            pass
    
    # ---- download and decrypt ---------------------------------------------
    
    @staticmethod
    def _read_exactly(resp, size):
        """Read exactly size bytes, or fewer only at the end of the data.
        A short read in the middle would shift the encrypted stripes and garble the audio."""
        parts, remaining = [], size
        while remaining > 0:
            part = resp.read(remaining)
            if not part:
                break
            parts.append(part)
            remaining -= len(part)
        return b''.join(parts)
    
    def _stream_and_decrypt(self):
        """Download the track, decrypt it and feed it to mpv"""
        try:
            req = Request(self.url)
            req.add_header('Cookie', f'arl={self.arl}')
            
            with urlopen(req, timeout=60) as resp:
                expected = resp.headers.get('Content-Length')
                expected = int(expected) if expected and expected.isdigit() else None
                received = 0
                chunk_index = 0
                
                while not self.stopped:
                    data = self._read_exactly(resp, STRIPE_SIZE)
                    if not data:
                        break
                    received += len(data)
                    
                    # Every 3rd stripe is encrypted (index 0, 3, 6, ...)
                    if chunk_index % 3 == 0 and len(data) == STRIPE_SIZE:
                        cipher = Blowfish.new(self.bf_key, Blowfish.MODE_CBC, IV)
                        data = cipher.decrypt(data)
                    
                    try:
                        self.process.stdin.write(data)
                    except (BrokenPipeError, OSError, ValueError) as e:
                        self.download_error = f"mpv closed its input: {e}"
                        return
                    chunk_index += 1
                
                if not self.stopped:
                    if expected is not None and received < expected:
                        self.download_error = f"download cut short ({received} of {expected} bytes)"
                    else:
                        self.download_complete = True
        except Exception as e:
            self.download_error = str(e)
            debug_print(f"DEBUG stream error: {e}")
        finally:
            # Closing stdin tells mpv the data has ended, so it plays the rest and exits.
            try:
                self.process.stdin.close()
            except Exception:
                pass


class DeezerGUI:
    """GTK3 GUI for Deezer Lite"""
    
    def __init__(self):
        ensure_default_options()
        self.api = None
        self.current_stream = None
        self.is_playing = False
        self.search_results = []
        self.playback_queue = []
        self.current_queue_index = -1
        self.active_playlist_name = None
        self._from_queue = False   # True while the playing track came from the playlist queue
        self.is_paused = False
        saved_repeat = get_option("repeat", "off")   # "off", "single" or "playlist"
        self.loop_enabled = saved_repeat if saved_repeat in ("single", "playlist") else False
        self.current_track_id = None
        self.current_track_duration = 0
        self._play_generation = 0   # lets a newer choice cancel a slower load
        self._playlist_request = 0
        self._lyrics_request = 0   # lets a newer track cancel a slower lyrics lookup
        self._lyrics_cache = {}    # track id -> (text, source name, synced lines)
        self._synced_lines = []    # [(seconds, line)] of the playing track, empty if not synced
        self._synced_times = []
        self._lyrics_line = -1     # index of the highlighted synced line
        self._lyrics_timer = None
        self.all_playlists = []
        
        self.window = Gtk.Window(title=APP_NAME)
        self.window.set_default_size(900, 600)
        self.window.connect("destroy", self.on_destroy)
        
        self.dark_mode = get_option("theme", "dark") != "light"  # dark by default
        
        self._build_ui()
        self._apply_theme()
        self._load_arl()
    
    def _load_arl(self):
        """Load the ARL cookie from options.txt"""
        arl = get_option("arl")
        if arl:
            if len(arl) > 100:  # Basic validation
                api = DeezerAPI(arl)
                self.status_label.set_text("Logging in...")
                
                def logged_in(_, error):
                    if error:
                        self.status_label.set_text(f"ARL found but invalid: {error}")
                        return
                    self.api = api
                    self.status_label.set_text(f"Logged in! Country: {api.country}, Formats: {', '.join(api.available_formats)}")
                    self._refresh_playlist_tabs()
                
                self._run_async(api.init, logged_in)
            else:
                if hasattr(self, 'status_label'):
                    self.status_label.set_text("The saved ARL seems too short. Get a fresh ARL from deezer.com")
        else:
            self._prompt_for_arl()
    
    def _run_async(self, work, done):
        """Run work() on a worker thread, then done(result, error) on the GTK thread"""
        def worker():
            try:
                result, error = work(), None
            except Exception as e:
                result, error = None, e
            
            def finish():
                done(result, error)
                return False
            
            GLib.idle_add(finish)
        
        threading.Thread(target=worker, daemon=True).start()
    
    def _prompt_for_arl(self):
        """Prompt user for ARL cookie"""
        dialog = Gtk.Dialog(parent=self.window, title="Enter ARL Cookie")
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                          Gtk.STOCK_OK, Gtk.ResponseType.OK)
        
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        
        label = Gtk.Label(label="Paste your ARL cookie from deezer.com:\n(F12 → Application → Cookies → arl)")
        box.pack_start(label, False, False, 0)
        
        entry = Gtk.Entry()
        entry.set_width_chars(60)
        box.pack_start(entry, False, False, 0)
        
        dialog.show_all()
        response = dialog.run()
        
        if response == Gtk.ResponseType.OK:
            arl = entry.get_text().strip()
            if len(arl) > 100:
                set_option("arl", arl)
                self._load_arl()
        
        dialog.destroy()

    def _load_playlists(self):
        """Load playlists from Deezer servers"""
        if not self.api:
            return []
        
        try:
            return self.api.get_user_playlists()
        except Exception as e:
            print(f"Error loading playlists: {e}")
            return []
    
    # Note: Playlists are now stored on Deezer servers, not locally
    
    def _create_playlist_dialog(self):
        """Dialog to create a new playlist"""
        dialog = Gtk.Dialog(parent=self.window, title="New Playlist")
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                          Gtk.STOCK_OK, Gtk.ResponseType.OK)
        
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        
        label = Gtk.Label(label="Playlist name:")
        box.pack_start(label, False, False, 0)
        
        entry = Gtk.Entry()
        entry.set_width_chars(40)
        entry.set_activates_default(True)  # Enter confirms
        dialog.set_default_response(Gtk.ResponseType.OK)
        box.pack_start(entry, False, False, 0)
        
        dialog.show_all()
        response = dialog.run()
        
        playlist_name = None
        if response == Gtk.ResponseType.OK:
            playlist_name = entry.get_text().strip()
        
        dialog.destroy()
        return playlist_name
    
    def _add_to_playlist_dialog(self, track_data):
        """Dialog to add track to existing playlist on Deezer servers"""
        if not self.api:
            self.status_label.set_text("Not logged in")
            return None
        
        playlists = self.all_playlists or self._load_playlists()
        
        if not playlists:
            self.status_label.set_text("No playlists found on your account")
            return None
        
        dialog = Gtk.Dialog(parent=self.window, title="Add to Playlist")
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                          Gtk.STOCK_OK, Gtk.ResponseType.OK)
        
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        
        label = Gtk.Label(label="Choose playlist:")
        box.pack_start(label, False, False, 0)
        
        combo = Gtk.ComboBoxText()
        for playlist in playlists:
            combo.append_text(playlist['name'])
        combo.set_active(0)
        box.pack_start(combo, False, False, 0)
        
        dialog.show_all()
        response = dialog.run()
        
        result = None
        if response == Gtk.ResponseType.OK:
            selected_index = combo.get_active()
            if selected_index >= 0 and selected_index < len(playlists):
                playlist = playlists[selected_index]
                
                try:
                    # Add track to playlist on Deezer servers
                    self.api.add_track_to_playlist(playlist['id'], track_data['id'])
                    self.status_label.set_text(f"Added '{track_data['title']}' to {playlist['name']}")
                    result = playlist['name']
                    
                    # Refresh playlist tabs to show updated content
                    self._refresh_playlist_tabs()
                    
                except Exception as e:
                    error_msg = f"Failed to add track: {e}"
                    self.status_label.set_text(error_msg)
                    self.show_error_dialog(error_msg)
        
        dialog.destroy()
        return result
    
    def _refresh_playlist_tabs(self):
        """Fetch the playlists, then rebuild the Playlists tab"""
        def loaded(playlists, error):
            if error:
                self.status_label.set_text(f"Error loading playlists: {error}")
            else:
                self._build_playlist_tab(playlists)
        
        self._run_async(self.api.get_user_playlists, loaded)
    
    def _build_playlist_tab(self, playlists):
        """Build the Playlists tab with list of all playlists"""
        def size(playlist):
            try:
                return int(playlist.get('nb_songs') or 0)
            except (TypeError, ValueError):
                return 0
        playlists = sorted(playlists, key=size, reverse=True)  # biggest first, ties keep Deezer's order
        current_widget = self.notebook.get_nth_page(self.notebook.get_current_page())
        
        # Remove the old Playlists tab if it exists (the Search and Lyrics tabs stay)
        old_page = getattr(self, 'playlists_page', None)
        if old_page is not None and self.notebook.page_num(old_page) >= 0:
            self.notebook.remove_page(self.notebook.page_num(old_page))
        if current_widget is old_page:
            current_widget = None
        
        # Create Playlists tab
        playlists_tab_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        
        # Header with refresh button
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        
        header_label = Gtk.Label(label="Your Playlists")
        header_label.set_halign(Gtk.Align.START)
        header_box.pack_start(header_label, False, False, 0)
        
        refresh_btn = Gtk.Button(label="🔄 Refresh")
        refresh_btn.connect("clicked", lambda w: self._refresh_playlist_tabs())
        header_box.pack_end(refresh_btn, False, False, 0)
        
        new_btn = Gtk.Button(label="New playlist")
        new_btn.connect("clicked", lambda w: self._create_new_playlist())
        header_box.pack_end(new_btn, False, False, 0)
        
        playlists_tab_box.pack_start(header_box, False, False, 0)
        
        # Scrolled window for playlist list
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        
        # Search bar for playlists
        playlist_search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        playlist_search_label = Gtk.Label(label="Search playlists:")
        playlist_search_box.pack_start(playlist_search_label, False, False, 0)
        
        self.playlist_search_entry = Gtk.Entry()
        self.playlist_search_entry.set_placeholder_text("Filter playlists...")
        self.playlist_search_entry.set_width_chars(1)
        playlist_search_box.pack_start(self.playlist_search_entry, True, True, 0)
        
        # Listbox for playlists
        self.playlist_listbox = Gtk.ListBox()
        self.playlist_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.playlist_listbox.connect("row-activated", self.on_playlist_selected)
        
        # Store original playlists for filtering
        self.all_playlists = playlists
        
        # Connect search entry to filter function
        self.playlist_search_entry.connect("changed", self._filter_playlists)
        
        if not playlists:
            no_playlists_label = Gtk.Label(label="No playlists found on your account.\nClick New playlist to make one.")
            no_playlists_label.set_halign(Gtk.Align.CENTER)
            no_playlists_label.set_vexpand(True)
        else:
            for playlist in playlists:
                row = Gtk.ListBoxRow()
                
                # Horizontal box for playlist info
                hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                hbox.set_margin_top(5)
                hbox.set_margin_bottom(5)
                hbox.set_margin_start(10)
                hbox.set_margin_end(10)
                
                # Playlist name and info
                vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                
                name_label = Gtk.Label(label=playlist['name'])
                name_label.set_halign(Gtk.Align.START)
                self._shrinkable(name_label, tooltip=True)
                name_label.get_style_context().add_class("bold")
                vbox.pack_start(name_label, False, False, 0)
                
                info_label = Gtk.Label(label=f"{playlist['nb_songs']} tracks")
                info_label.set_halign(Gtk.Align.START)
                info_label.get_style_context().add_class("dim-label")
                vbox.pack_start(info_label, False, False, 0)
                
                hbox.pack_start(vbox, True, True, 0)
                
                # Store playlist data in row
                row.playlist_data = playlist
                row.add(hbox)
                
                self.playlist_listbox.add(row)
            
            # Pack search box and listbox in a vertical box
        playlist_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        playlist_container.pack_start(playlist_search_box, False, False, 0)
        if not playlists:
            playlist_container.pack_start(no_playlists_label, True, True, 0)
        playlist_container.pack_start(self.playlist_listbox, True, True, 0)
        
        scrolled.add(playlist_container)
        
        playlists_tab_box.pack_start(scrolled, True, True, 0)
        
        # Add to notebook
        playlists_tab_box.show_all()
        self.playlists_page = playlists_tab_box
        self.notebook.insert_page(playlists_tab_box, Gtk.Label(label="Playlists"), 1)   # right after Search
        if current_widget is not None:
            self.notebook.set_current_page(self.notebook.page_num(current_widget))
    

    def _filter_playlists(self, entry):
        """Filter playlist listbox based on search text"""
        search_text = entry.get_text().lower()
        
        # Clear current listbox
        for child in self.playlist_listbox.get_children():
            self.playlist_listbox.remove(child)
        
        # Add filtered playlists
        for playlist in self.all_playlists:
            # Check if playlist name matches search
            if (search_text in playlist['name'].lower() or not search_text):
                row = Gtk.ListBoxRow()
                hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                
                # Playlist icon and info
                icon_label = Gtk.Label(label="🎵")
                hbox.pack_start(icon_label, False, False, 0)
                
                vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                name_label = Gtk.Label(label=playlist['name'])
                name_label.set_halign(Gtk.Align.START)
                self._shrinkable(name_label, tooltip=True)
                tracks_label = Gtk.Label(label=f"{playlist['nb_songs']} tracks")
                tracks_label.set_halign(Gtk.Align.START)
                tracks_label.get_style_context().add_class("dim-label")
                
                vbox.pack_start(name_label, False, False, 0)
                vbox.pack_start(tracks_label, False, False, 0)
                hbox.pack_start(vbox, True, True, 0)
                
                row.playlist_data = playlist
                row.add(hbox)
                self.playlist_listbox.add(row)
        
        self.playlist_listbox.show_all()

    def on_playlist_selected(self, listbox, row=None):
        """Handle playlist selection - show tracks in detail view"""
        if row is None:
            row = listbox.get_selected_row()
        if not row or not hasattr(row, 'playlist_data'):
            return
        
        playlist = row.playlist_data
        
        # Create dialog to show playlist tracks
        dialog = Gtk.Dialog(parent=self.window, title=f"{playlist['name']} - {playlist['nb_songs']} tracks")
        dialog.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        dialog.set_default_size(800, 600)
        
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        
        # Control buttons
        control_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        
        # Playlist play button - icon only
        play_btn = Gtk.Button()
        play_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
        play_btn.set_image(play_icon)
        play_btn.connect("clicked", lambda w: self._play_playlist(playlist['id'], playlist.get('name', 'Unknown Playlist'), shuffle=False))
        control_box.pack_start(play_btn, False, False, 0)
        
        shuffle_btn = Gtk.Button(label="🔀 Shuffle")
        shuffle_btn.connect("clicked", lambda w: self._play_playlist(playlist['id'], playlist['name'], shuffle=True))
        control_box.pack_start(shuffle_btn, False, False, 0)
        
        remove_btn = Gtk.Button(label="🗑 Remove from playlist")
        remove_btn.set_tooltip_text("Remove the selected songs from this playlist (Delete key)")
        remove_btn.set_sensitive(False)   # until something is selected
        control_box.pack_end(remove_btn, False, False, 0)
        
        box.pack_start(control_box, False, False, 0)
        
        # Treeview for tracks
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        
        store = Gtk.ListStore(str, str, str, str, str, int)  # id, title, artist, album, duration, position in playlist
        
        # Function to filter the queue based on search text
        def filter_queue(search_text):
            # Clear and repopulate store based on search
            store.clear()
            search_lower = search_text.lower()
            
            for i, track in enumerate(self.playback_queue):
                # Check if track matches search (title, artist, or album)
                matches = (search_lower in track['title'].lower() or 
                          search_lower in track['artist'].lower() or 
                          search_lower in track['album'].lower())
                
                if matches or not search_text:  # Show all if no search text
                    duration_min = track['duration'] // 60
                    duration_sec = track['duration'] % 60
                    duration_str = f"{duration_min}:{duration_sec:02d}"
                    
                    # Highlight current track
                    if i == self.current_queue_index:
                        store.append([track['id'], f"▶ {track['title']}", track['artist'], track['album'], i])
                    else:
                        store.append([track['id'], track['title'], track['artist'], track['album'], i])
        
        treeview = Gtk.TreeView(model=store)
        treeview.connect("row-activated", self.on_track_activated)
        treeview.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)   # ctrl/shift-click several songs
        
        columns = [("Title", 1), ("Artist", 2), ("Album", 3), ("Duration", 4)]
        for title, col_id in columns:
            renderer = Gtk.CellRendererText()
            column = Gtk.TreeViewColumn(title, renderer, text=col_id)
            column.set_resizable(True)
            treeview.append_column(column)
        
        scrolled.add(treeview)
        box.pack_start(scrolled, True, True, 0)
        
        state = {"closed": False, "removed": False}   # closed: dialog is gone; removed: something was deleted
        
        def load():
            """(Re)load the tracks in the background. Positions change after a removal, so the
            list is always re-read from Deezer rather than patched locally."""
            def fill(tracks, error):
                if state["closed"]:
                    return
                treeview.set_sensitive(True)
                if error:
                    self.status_label.set_text(f"Error loading playlist: {error}")
                    return
                store.clear()
                for track in tracks:
                    store.append([str(track['id']), track['title'], track['artist'], track['album'],
                                  self._format_time(track['duration']), track.get('position', 0)])
                dialog.set_title(f"{playlist['name']} - {len(tracks)} tracks")
                self.status_label.set_text(f"Loaded {len(tracks)} tracks from {playlist['name']}")
            
            self.status_label.set_text(f"Loading tracks for {playlist['name']}...")
            self._run_async(lambda: self.api.get_playlist_tracks(playlist['id']), fill)
        
        def remove_selected(*_):
            model, paths = treeview.get_selection().get_selected_rows()
            chosen = [(model[p][0], model[p][5], model[p][1]) for p in paths]   # id, position, title
            if not chosen:
                return
            if len(chosen) == 1:
                question = f"Remove \u201c{chosen[0][2]}\u201d from \u201c{playlist['name']}\u201d?"
            else:
                question = f"Remove {len(chosen)} songs from \u201c{playlist['name']}\u201d?"
            if not self._confirm(dialog, question, "This also removes them from the playlist on your Deezer account."):
                return
            
            remove_btn.set_sensitive(False)
            treeview.set_sensitive(False)   # positions are stale until the list is reloaded
            self.status_label.set_text("Removing...")
            
            def removed(_, error):
                if error:
                    message = f"Failed to remove from playlist: {error}"
                    self.status_label.set_text(message)
                    if not state["closed"]:
                        self.show_error_dialog(message)
                else:
                    state["removed"] = True
                    count = len(chosen)
                    self.status_label.set_text(
                        f"Removed {count} song{'s' if count != 1 else ''} from {playlist['name']}")
                if state["closed"]:
                    if state["removed"]:
                        self._refresh_playlist_tabs()   # the dialog is gone; just update the counts
                    return
                load()   # show what the playlist really looks like now
            
            pairs = [(track_id, position) for track_id, position, _ in chosen]
            self._run_async(lambda: self.api.remove_tracks_from_playlist(playlist['id'], pairs), removed)
        
        remove_btn.connect("clicked", remove_selected)
        treeview.get_selection().connect(
            "changed", lambda sel: remove_btn.set_sensitive(sel.count_selected_rows() > 0))
        
        def on_key(widget, event):
            if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
                remove_selected()
                return True
            return False
        treeview.connect("key-press-event", on_key)
        
        load()   # in the background, so the window opens at once
        
        dialog.show_all()
        dialog.run()
        state["closed"] = True
        dialog.destroy()
        if state["removed"]:
            self._refresh_playlist_tabs()   # so the track counts on the Playlists tab are right
    
    def _confirm(self, parent, question, detail=""):
        """Ask a yes/no question; True if the user said yes"""
        dialog = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.YES_NO, text=question)
        if detail:
            dialog.format_secondary_text(detail)
        answer = dialog.run() == Gtk.ResponseType.YES
        dialog.destroy()
        return answer
    
    def _play_playlist(self, playlist_id, playlist_name, shuffle=False):
        """Play all tracks in a playlist (optionally shuffled)"""
        self._playlist_request += 1
        request = self._playlist_request
        self.status_label.set_text("Loading playlist...")
        
        def start(tracks, error):
            if request != self._playlist_request:
                return  # something else was chosen meanwhile
            if error:
                self.status_label.set_text(f"Error playing playlist: {error}")
                self.show_error_dialog(f"Error playing playlist: {error}")
                return
            if not tracks:
                self.status_label.set_text("Playlist is empty")
                return
            
            # Remembered for loop mode
            self.was_shuffled = shuffle
            if shuffle:
                import random
                random.shuffle(tracks)
            
            self.playback_queue = tracks
            self.current_queue_index = 0
            self.active_playlist_name = playlist_name
            self.coming_up_btn.show()
            self.treeview.get_selection().unselect_all()
            self._play_track_from_queue(0)
        
        self._run_async(lambda: self.api.get_playlist_tracks(playlist_id), start)
    
    def _create_new_playlist(self):
        """Ask for a name and create the playlist on Deezer"""
        name = self._create_playlist_dialog()
        if not name:
            return
        try:
            self.api.create_playlist(name)
        except Exception as e:
            self.status_label.set_text(f"Failed to create playlist: {e}")
            self.show_error_dialog(f"Failed to create playlist: {e}")
            return
        self._refresh_playlist_tabs()
        self.status_label.set_text(f"Created private playlist '{name}'")
    
    @staticmethod
    def _shrinkable(label, tooltip=False):
        """Let a label be squeezed instead of forcing the window wider: it ends in "..." when short of room.
        (A label's minimum width is otherwise the full width of its text.)"""
        label.set_ellipsize(3)   # Pango.EllipsizeMode.END
        if tooltip:   # the full text stays readable on hover
            label.connect("notify::label", lambda l, _: l.set_tooltip_text(l.get_text()))
        return label
    
    def _build_lyrics_tab(self):
        """Lyrics tab: shows the lyrics of the track that is playing, as plain text"""
        lyrics_tab_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        lyrics_tab_box.set_margin_top(8)
        
        self.lyrics_title_label = Gtk.Label()
        self.lyrics_title_label.set_xalign(0.5)
        self.lyrics_title_label.set_ellipsize(3)   # Pango.EllipsizeMode.END
        lyrics_tab_box.pack_start(self.lyrics_title_label, False, False, 0)
        
        self.lyrics_source_label = Gtk.Label()
        self.lyrics_source_label.set_xalign(0.5)
        self.lyrics_source_label.set_opacity(0.6)
        lyrics_tab_box.pack_start(self.lyrics_source_label, False, False, 0)
        
        scrolled = Gtk.ScrolledWindow()
        # AUTOMATIC (not NEVER) on purpose: with NEVER the window could not get narrower than the longest
        # lyric line. The text still wraps to the available width, so no scrollbar is actually shown.
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.lyrics_view = Gtk.TextView()
        self.lyrics_view.set_editable(False)
        self.lyrics_view.set_cursor_visible(False)
        self.lyrics_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.lyrics_view.set_justification(Gtk.Justification.CENTER)
        self.lyrics_view.set_left_margin(20)
        self.lyrics_view.set_right_margin(20)
        self.lyrics_view.set_top_margin(10)
        self.lyrics_view.set_bottom_margin(20)
        self.lyrics_view.set_pixels_below_lines(4)
        self.lyrics_buffer = self.lyrics_view.get_buffer()
        self.lyrics_tag = self.lyrics_buffer.create_tag("lyrics", scale=1.25)
        # Created second, so it wins over "lyrics" where both apply (the line being sung)
        self.lyrics_current_tag = self.lyrics_buffer.create_tag("lyrics-current", weight=700)
        self.lyrics_mark = self.lyrics_buffer.create_mark("lyric-line", self.lyrics_buffer.get_start_iter(), True)
        scrolled.add(self.lyrics_view)
        lyrics_tab_box.pack_start(scrolled, True, True, 0)
        
        self.lyrics_follow_check = Gtk.CheckButton(label="Follow along (auto-scroll)")
        self.lyrics_follow_check.set_active(get_option("lyrics_follow", "1") != "0")
        self.lyrics_follow_check.connect("toggled", self._on_lyrics_follow_toggled)
        self.lyrics_follow_check.set_halign(Gtk.Align.CENTER)
        lyrics_tab_box.pack_start(self.lyrics_follow_check, False, False, 0)
        
        self._show_lyrics_message("Play a song to see its lyrics here.")
        self.notebook.append_page(lyrics_tab_box, Gtk.Label(label="Lyrics"))
    
    def _show_lyrics_message(self, message, title="", source=""):
        """Put plain text (lyrics or a status message) into the Lyrics tab"""
        self._set_synced_lyrics([])   # also stops the sync timer
        self.lyrics_title_label.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>" if title else "")
        self.lyrics_source_label.set_text(source)
        self.lyrics_buffer.set_text("")
        self.lyrics_buffer.insert_with_tags(self.lyrics_buffer.get_end_iter(), message, self.lyrics_tag)
        self.lyrics_view.scroll_to_iter(self.lyrics_buffer.get_start_iter(), 0.0, False, 0.0, 0.0)
    
    def _show_lyrics_result(self, text, source, synced, title):
        """Show found lyrics: timed lines follow the music, anything else is plain text"""
        if synced:
            self._show_lyrics_message("\n".join(line for _, line in synced), title, f"Source: {source} · synced")
            self._set_synced_lyrics(synced)
        else:
            self._show_lyrics_message(text, title, f"Source: {source}")
    
    def _set_synced_lyrics(self, synced):
        """Remember the timed lines (or clear them) and start/stop the sync timer"""
        self._cancel_timer('_lyrics_timer')
        self._synced_lines = list(synced)
        self._synced_times = [seconds for seconds, _ in self._synced_lines]
        self._lyrics_line = -1
        self._refresh_lyrics_colors()   # dimmed for synced lyrics, normal otherwise
        if self._synced_lines:
            self._lyrics_timer = GLib.timeout_add(200, self._sync_lyrics)
            self._sync_lyrics()
    
    def _lyrics_colors(self):
        """(normal, dimmed) text colours taken from the current theme"""
        normal = self.lyrics_view.get_style_context().get_color(Gtk.StateFlags.NORMAL)
        dimmed = normal.copy()
        dimmed.alpha = 0.5
        return normal, dimmed
    
    def _refresh_lyrics_colors(self):
        """Dim the lines that are not being sung; call again after a theme switch"""
        normal, dimmed = self._lyrics_colors()
        self.lyrics_current_tag.set_property("foreground-rgba", normal)
        self.lyrics_tag.set_property("foreground-rgba", dimmed if self._synced_lines else normal)
    
    def _sync_lyrics(self):
        """Timer: highlight (and scroll to) the line that matches the playback position"""
        if not self._synced_lines:
            self._lyrics_timer = None
            return False   # stop the timer
        
        position = self.current_stream.get_position() if self.current_stream else None
        if position is None:
            return True
        
        # last line whose time has been reached; -1 while the intro is still playing
        index = bisect.bisect_right(self._synced_times, position + 0.1) - 1
        if index == self._lyrics_line:
            return True
        self._lyrics_line = index
        
        self._refresh_lyrics_colors()
        buf = self.lyrics_buffer
        buf.remove_tag(self.lyrics_current_tag, buf.get_start_iter(), buf.get_end_iter())
        if index >= 0 and self._synced_lines[index][1]:   # blank lines (instrumental gaps) get no highlight
            start = buf.get_iter_at_line(index)
            end = start.copy()
            end.forward_to_line_end()
            buf.apply_tag(self.lyrics_current_tag, start, end)
            if self.lyrics_follow_check.get_active():
                buf.move_mark(self.lyrics_mark, start)
                self.lyrics_view.scroll_to_mark(self.lyrics_mark, 0.0, True, 0.0, 0.5)   # keep it mid-screen
        return True
    
    def _on_lyrics_follow_toggled(self, check):
        set_option("lyrics_follow", "1" if check.get_active() else "0")
        if check.get_active():
            self._lyrics_line = -2   # force the next tick to scroll back to the current line
    
    def _load_lyrics(self, track_id, title, artist, album='', duration=0):
        """Look the lyrics up in the background and show them in the Lyrics tab"""
        self._lyrics_request += 1
        request = self._lyrics_request
        track_id = str(track_id)
        heading = f"{title} - {artist}"
        
        cached = self._lyrics_cache.get(track_id)
        if cached:
            self._show_lyrics_result(*cached, heading)
            return
        
        self._show_lyrics_message("Loading lyrics...", heading)
        
        def done(result, error):
            if request != self._lyrics_request:
                return   # another track started meanwhile
            text, source, synced = result if result else (None, None, [])
            if text:
                self._lyrics_cache[track_id] = (text, source, synced)
                self._show_lyrics_result(text, source, synced, heading)
            else:
                self._show_lyrics_message("No lyrics found for this track.", heading)
        
        self._run_async(lambda: self.api.get_lyrics(track_id, title, artist, album, duration), done)
    
    def _build_ui(self):
        """Build the GUI layout"""
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        main_box.set_margin_top(10)
        main_box.set_margin_bottom(10)
        main_box.set_margin_start(10)
        main_box.set_margin_end(10)
        
        # Notebook for tabs (Search + Playlists)
        self.notebook = Gtk.Notebook()
        main_box.pack_start(self.notebook, True, True, 0)
        
        # Search tab
        search_tab_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        
        # Search bar
        search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        
        self.search_entry = Gtk.Entry()
        self.search_entry.set_placeholder_text("Search for songs...")
        self.search_entry.set_width_chars(1)   # may shrink; it still takes all spare room
        self.search_entry.connect("activate", self.on_search)
        search_box.pack_start(self.search_entry, True, True, 0)
        
        search_btn = Gtk.Button(label="Search")
        search_btn.connect("clicked", self.on_search)
        search_box.pack_start(search_btn, False, False, 0)
        
        add_to_playlist_btn = Gtk.Button(label="♪ Add to Playlist")
        add_to_playlist_btn.connect("clicked", self.on_add_selected_to_playlist)
        search_box.pack_start(add_to_playlist_btn, False, False, 5)
        
        # Note: Playlist creation not yet implemented via API
        # new_playlist_btn = Gtk.Button(label="+ New Playlist")
        # new_playlist_btn.connect("clicked", lambda w: self._create_new_playlist())
        # search_box.pack_start(new_playlist_btn, False, False, 5)
        
        search_tab_box.pack_start(search_box, False, False, 0)
        
        # Results treeview (inside search tab)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        
        self.store = Gtk.ListStore(str, str, str, str, str)  # id, title, artist, album, duration
        
        self.treeview = Gtk.TreeView(model=self.store)
        self.treeview.connect("row-activated", self.on_track_activated)
        
        columns = [
            ("Title", 1),
            ("Artist", 2), 
            ("Album", 3),
            ("Duration", 4),
        ]
        
        for i, (title, col_id) in enumerate(columns):
            renderer = Gtk.CellRendererText()
            column = Gtk.TreeViewColumn(title, renderer, text=col_id)
            column.set_resizable(True)
            self.treeview.append_column(column)
        
        scrolled.add(self.treeview)
        search_tab_box.pack_start(scrolled, True, True, 0)
        
        # Add search tab to notebook
        self.notebook.append_page(search_tab_box, Gtk.Label(label="Search"))
        
        # Lyrics tab
        self._build_lyrics_tab()
        
        # Playback controls
        control_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        
        # Combined play/pause button - icon only
        self.play_pause_btn = Gtk.Button()
        play_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
        self.play_pause_btn.set_image(play_icon)
        self.play_pause_btn.connect("clicked", self.on_play_pause_toggle)
        control_box.pack_start(self.play_pause_btn, False, False, 0)
        
        self.stop_btn = Gtk.Button()
        self.stop_btn.set_image(Gtk.Image.new_from_icon_name("media-playback-stop-symbolic", Gtk.IconSize.BUTTON))
        self.stop_btn.set_tooltip_text("Stop")
        self.stop_btn.connect("clicked", self.on_stop)
        self.stop_btn.set_sensitive(False)
        control_box.pack_start(self.stop_btn, False, False, 0)
        
        skip_btn = Gtk.Button()
        skip_btn.set_image(Gtk.Image.new_from_icon_name("media-skip-forward-symbolic", Gtk.IconSize.BUTTON))
        skip_btn.set_tooltip_text("Skip")
        skip_btn.connect("clicked", self.on_skip)
        control_box.pack_start(skip_btn, False, False, 0)
        
        # Loop button
        self.loop_btn = Gtk.Button()
        self.loop_btn.connect("clicked", self.on_loop_toggle)
        control_box.pack_start(self.loop_btn, False, False, 0)
        self._update_loop_button()
        
        # Quality selector
        # Quality selection - only show if --quality-selector flag is used
        import sys
        self.show_quality_selector = "--quality-selector" in sys.argv
        
        if self.show_quality_selector:
            quality_label = Gtk.Label(label="Quality:")  # Create the label that was missing
            control_box.pack_start(quality_label, False, False, 5)
            
            self.quality_combo = Gtk.ComboBoxText()
            for fmt in ['MP3_128', 'MP3_320', 'FLAC']:  # MP3_128 first since FLAC usually fails
                self.quality_combo.append_text(fmt)
            self.quality_combo.set_active(0)  # Default to MP3_128
            control_box.pack_start(self.quality_combo, False, False, 0)
            
        self.coming_up_btn = Gtk.Button()
        self.coming_up_btn.set_image(Gtk.Image.new_from_icon_name("view-list-symbolic", Gtk.IconSize.BUTTON))
        self.coming_up_btn.set_tooltip_text("Coming up")
        self.coming_up_btn.connect("clicked", self._show_queue_dialog)
        self.coming_up_btn.set_no_show_all(True)  # Hide by default, show when playlist active
        control_box.pack_start(self.coming_up_btn, False, False, 5)

        # Volume control button with popup slider
        volume_button = Gtk.Button(label="🔊")
        volume_button.connect("clicked", self._toggle_volume_popup)
        control_box.pack_start(volume_button, False, False, 0)
        
        # Create volume popover (proper GTK3 way to do small popups)
        self.volume_popover = Gtk.Popover.new(volume_button)
        self.volume_popover.set_position(Gtk.PositionType.TOP)  # Position above the button
        self.volume_popover.set_modal(False)  # Don't block other windows
        
        # Volume popover content
        volume_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        volume_box.set_border_width(5)  # Smaller border for popover
        
        # Volume percentage label
        self.volume_label = Gtk.Label(label="100%")
        volume_box.pack_start(self.volume_label, False, False, 0)
        
        # Vertical volume slider - make it longer
        self.volume_slider = Gtk.Scale.new_with_range(Gtk.Orientation.VERTICAL, 0, 100, 1)
        self.volume_slider.set_draw_value(False)
        self.volume_slider.set_inverted(True)  # Top is high volume
        try:
            saved_volume = int(get_option("volume", "100"))
        except ValueError:
            saved_volume = 100  # first run: full volume
        saved_volume = max(0, min(100, saved_volume))
        self.volume_slider.set_value(saved_volume)
        self.volume_label.set_text(f"{saved_volume}%")
        self.volume_slider.connect("value-changed", self._on_volume_changed)
        # Make the slider take up most of the space and add some padding
        self.volume_slider.set_size_request(-1, 150)  # Fixed height for longer slider
        volume_box.pack_start(self.volume_slider, True, True, 0)
        
        self.volume_popover.add(volume_box)
        # Don't show the popover immediately - it will be shown when button is clicked
        # The popover starts hidden by default
        
        # Popover manages its own visibility
        
        # Dark/light mode toggle, top right
        self.theme_btn = Gtk.Button()
        self.theme_btn.connect("clicked", self._toggle_theme)
        self.theme_btn.show()
        self.notebook.set_action_widget(self.theme_btn, Gtk.PackType.END)
        
        # Seek bar and time labels
        self.time_label = Gtk.Label(label="0:00")
        control_box.pack_start(self.time_label, False, False, 5)
        
        self.seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.seek_scale.set_draw_value(False)
        self.seek_scale.set_hexpand(True)
        self.seek_scale.set_can_focus(False)  # Prevent focus grabbing issues
        control_box.pack_start(self.seek_scale, True, True, 0)
        
        self.duration_label = Gtk.Label(label="0:00")
        control_box.pack_start(self.duration_label, False, False, 5)

        # Connect seek bar events
        self.seek_scale.connect("button-release-event", self.on_seek_released)

        # Pack control box into main layout
        main_box.pack_start(control_box, False, False, 0)

        # Note: Playlists will be loaded after ARL is initialized
        
        # Status label and now playing at bottom
        bottom_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        
        self.status_label = Gtk.Label(label="Ready")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_xalign(0)
        self._shrinkable(self.status_label, tooltip=True)
        bottom_hbox.pack_start(self.status_label, True, True, 0)  # Status takes available space
        
        # Now Playing label on the right
        self.now_playing_label = Gtk.Label(label="No track playing")
        self._shrinkable(self.now_playing_label, tooltip=True)
        self.now_playing_label.set_max_width_chars(40)   # as wide as 40 characters when there is room, but no wider
        self.now_playing_label.set_halign(Gtk.Align.END)
        bottom_hbox.pack_start(self.now_playing_label, False, False, 5)  # Fixed on right
        
        main_box.pack_start(bottom_hbox, False, False, 0)

        self.window.add(main_box)

        self.window.show_all()

    def on_search(self, widget):
        """Handle search"""
        query = self.search_entry.get_text().strip()
        if not query or not self.api:
            return
        
        self.status_label.set_text(f"Searching for '{query}'...")
        
        # Run search in thread to avoid blocking UI
        threading.Thread(target=self._do_search, args=(query,), daemon=True).start()
    
    def _do_search(self, query):
        """Perform the actual search"""
        try:
            results = self.api.search(query)
            
            GLib.idle_add(self._update_results, results)
        except Exception as e:
            error_msg = f"Search error: {e}"
            GLib.idle_add(self.status_label.set_text, error_msg)
            GLib.idle_add(self.show_error_dialog, error_msg)
    
    def _update_results(self, results):
        """Update the treeview with search results"""
        self.store.clear()
        self.search_results = results
        
        for track in results:
            duration_min = track['duration'] // 60
            duration_sec = track['duration'] % 60
            duration_str = f"{duration_min}:{duration_sec:02d}"
            
            self.store.append([
                track['id'],
                track['title'],
                track['artist'],
                track['album'],
                duration_str
            ])
        
        # Auto-select first row and update duration label
        if len(results) > 0 and hasattr(self, 'treeview') and self.treeview:
            self.treeview.get_selection().select_path(0)
            duration_str = self.store[self.store.get_iter_first()][4]
            self.duration_label.set_text(duration_str)
        
        self.status_label.set_text(f"Found {len(results)} results. Double-click to play.")
    
    def on_add_selected_to_playlist(self, widget):
        """Add currently selected track to a playlist"""
        if not (hasattr(self, 'treeview') and self.treeview):
            return
        selection = self.treeview.get_selection()
        model, tree_iter = selection.get_selected()
        
        if tree_iter:
            track_data = {
                'id': model[tree_iter][0],
                'title': model[tree_iter][1],
                'artist': model[tree_iter][2],
                'album': model[tree_iter][3],
                'duration': self._parse_duration(model[tree_iter][4])
            }
            self._add_to_playlist_dialog(track_data)

    def _parse_duration(self, duration_str):
        """Parse duration string like '3:45' to seconds"""
        if ':' in duration_str:
            parts = duration_str.split(':')
            return int(parts[0]) * 60 + int(parts[1])
        return 0

    def on_track_activated(self, treeview, path, column):
        """Handle double-click on track"""
        track_id = treeview.get_model()[path][0]   # the activated row (get_selected() fails on multi-select lists)
        self._playlist_request += 1
        self._play_track(track_id)


    def _verify_audio_playing(self):
        """Verify that audio is actually playing, not just data streaming"""
        try:
            # Check if mpv process is still alive
            if self.current_stream and hasattr(self.current_stream, 'process'):
                proc = self.current_stream.process
                if proc.poll() is None:  # Process is alive
                    print("DEBUG audio verification: mpv process alive")
                    
                    # Try to get position via IPC to see if playback is progressing
                    import time
                    for attempt in range(3):
                        pos = self.get_position()
                        if pos is not None and pos > 0:
                            debug_print(f"DEBUG audio verification: playback progressing, position={pos}")
                            return True
                        time.sleep(0.5)
                    
                    print("DEBUG audio verification: no position data available")
                else:
                    print("DEBUG audio verification: mpv process dead")
            else:
                print("DEBUG audio verification: no active stream")
                
        except Exception as e:
            debug_print(f"DEBUG audio verification error: {e}")
        
        return False


    def _handle_track_load_failure(self, track_id):
        """Handle when a track fails to load - safe for GTK main thread"""
        try:
            debug_print(f"DEBUG handling track load failure for {track_id}")
            self.status_label.set_text(f"Failed to load track {track_id} - no available formats")
            # Reset player state safely
            self.is_playing = False
            self.update_play_button()
        except Exception as e:
            debug_print(f"DEBUG error in track failure handler: {e}")


    def _find_track_by_metadata(self, title, artist, album=None, duration=None):
        """Search for a track by its metadata when original ID fails"""
        try:
            debug_print(f"DEBUG searching for track by metadata: {title} by {artist}")
            
            # Build search query
            search_query = f"{title} {artist}"
            if album:
                search_query += f" {album}"
                
            debug_print(f"DEBUG search query: {search_query}")
            
            # Search using the existing search API
            results = self.api.search(search_query, 'track', limit=10)
            
            if not results or 'data' not in results:
                debug_print(f"DEBUG no search results found")
                return None
            
            best_match = None
            best_score = 0
            
            for result in results['data']:
                score = 0
                
                # Title matching (exact or contains)
                result_title = result.get('title', '').lower()
                if title.lower() in result_title or result_title in title.lower():
                    score += 3
                
                # Artist matching
                result_artist = result.get('artist', {}).get('name', '').lower()
                if artist.lower() in result_artist or result_artist in artist.lower():
                    score += 2
                
                # Album matching (if provided)
                if album:
                    result_album = result.get('album', {}).get('title', '').lower()
                    if album.lower() in result_album or result_album in album.lower():
                        score += 1
                
                # Duration matching (within 5 seconds)
                if duration and 'duration' in result:
                    result_duration = result['duration']
                    if abs(result_duration - duration) <= 5:
                        score += 2
                
                debug_print(f"DEBUG candidate {result.get('id')}: score={score}")
                
                if score > best_score:
                    best_score = score
                    best_match = result
            
            # Require minimum score of 4 for a good match
            if best_match and best_score >= 4:
                debug_print(f"DEBUG found matching track: {best_match.get('id')} (score: {best_score})")
                return str(best_match.get('id'))
            else:
                debug_print(f"DEBUG no good match found (best score: {best_score})")
                return None
                
        except Exception as e:
            debug_print(f"DEBUG error in metadata search: {e}")
            import traceback
            traceback.print_exc()
            return None


    def _get_track_metadata_and_search(self, track_id):
        """Get track metadata and search for alternative if needed"""
        try:
            debug_print(f"DEBUG getting metadata for track {track_id} to enable fallback search")
            
            # Get basic track info from the API
            track_data = self.api._make_request('song.getListData', {'sng_ids': [track_id]})
            
            if not track_data or 'data' not in track_data or not track_data['data']:
                debug_print(f"DEBUG could not get metadata for track {track_id}")
                return None
            
            track_item = track_data['data'][0]
            title = track_item.get('SNG_TITLE', '')
            artist = track_item.get('ART_NAME', '') 
            album = track_item.get('ALB_TITLE', '')
            duration = track_item.get('DURATION')
            
            debug_print(f"DEBUG extracted metadata: title='{title}', artist='{artist}', album='{album}', duration={duration}")
            
            if not title or not artist:
                debug_print(f"DEBUG insufficient metadata for search fallback")
                return None
            
            # Search for alternative track
            return self._find_track_by_metadata(title, artist, album, duration)
            
        except Exception as e:
            debug_print(f"DEBUG error getting track metadata: {e}")
            import traceback
            traceback.print_exc()
            return None


    def _play_track(self, track_id, from_queue=False):
        """Fetch a track's stream in the background, then start playing it.
        from_queue says whether the track is an entry of the playlist queue."""
        if not self.api:
            return
        
        track_id = str(track_id)
        self.on_stop(None)  # also cancels any load still in progress
        self.current_track_id = track_id
        self._from_queue = bool(from_queue and self.playback_queue)
        generation = self._play_generation
        self.status_label.set_text("Loading track...")
        
        format_pref = "MP3_128"
        if self.show_quality_selector:
            format_pref = self.quality_combo.get_active_text()
        
        def start(info, error):
            if generation != self._play_generation:
                return  # stopped, or another track was chosen
            try:
                if error:
                    raise error
                self._start_stream(info)
            except Exception as e:
                print(f"ERROR: Playback error for track {track_id}: {e}")
                self.status_label.set_text(f"Error playing track {track_id} - skipping")
                next_index = self.current_queue_index + 1
                if self._from_queue and next_index < len(self.playback_queue):
                    self._play_track_from_queue(next_index)
        
        self._run_async(lambda: self.api.get_track_url(track_id, format_pref), start)
    
    def _start_stream(self, info):
        """Start mpv for a fetched track and update the controls (GTK thread)"""
        self.current_stream = DecryptingStream(
            info['url'], info['bf_key'], self.api.arl,
            track_finished_callback=lambda stream, status: GLib.idle_add(self._on_stream_ended, stream, status),
            volume=int(self.volume_slider.get_value()))
        self.current_stream.start()
        
        self.is_playing = True
        self.is_paused = False
        self.current_track_duration = info['duration']
        self.duration_label.set_text(self._format_time(info['duration']))
        self.now_playing_label.set_text(f"🎵 {info['title']} - {info['artist']}")
        self.play_pause_btn.set_image(
            Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON))
        self.stop_btn.set_sensitive(True)
        
        status = f"Playing: {info['title']} - {info['artist']}"
        if self._from_queue and self.current_queue_index >= 0:
            status += (f" ({self.current_queue_index + 1}/{len(self.playback_queue)})"
                       f" from {self.active_playlist_name}")
        self.status_label.set_text(status)
        
        self._load_lyrics(self.current_track_id, info['title'], info['artist'],
                          info.get('album', ''), info['duration'])
        
        if getattr(self, '_seek_bar_timer', None) is None:
            self._seek_bar_timer = GLib.timeout_add(500, self.update_seek_bar)
    

    def on_skip(self, button):
        """Play the next queued track, or the next search result"""
        if self._from_queue and self.playback_queue:
            next_index = self.current_queue_index + 1
            if next_index >= len(self.playback_queue):
                if self.loop_enabled != "playlist":
                    self.status_label.set_text("No more tracks in the queue")
                    return
                next_index = 0
            self._play_track_from_queue(next_index)
            return
        
        ids = [row[0] for row in self.store]
        if self.current_track_id in ids:
            next_index = ids.index(self.current_track_id) + 1
            if next_index < len(ids):
                self.treeview.get_selection().select_path(next_index)
                self._play_track(ids[next_index])
                return
        self.status_label.set_text("Nothing to skip to")
    
    def on_loop_toggle(self, button):
        """Cycle repeat mode: off -> this track -> playlist -> off"""
        if self.loop_enabled == False:
            self.loop_enabled = "single"
            self.status_label.set_text("Repeat: this track")
        elif self.loop_enabled == "single":
            self.loop_enabled = "playlist"
            self.status_label.set_text("Repeat: playlist (this track if no playlist is playing)")
        else:
            self.loop_enabled = False
            self.status_label.set_text("Repeat: off")
        set_option("repeat", self.loop_enabled or "off")
        self._update_loop_button()

    def _update_loop_button(self):
        """Off is a dimmed icon; either repeat mode is full strength and highlighted"""
        ctx = self.loop_btn.get_style_context()
        if self.loop_enabled == "single":
            self.loop_btn.set_label("🔂")
            self.loop_btn.set_tooltip_text("Repeat this track")
        elif self.loop_enabled == "playlist":
            self.loop_btn.set_label("🔁")
            self.loop_btn.set_tooltip_text("Repeat the playlist (this track if no playlist is playing)")
        else:
            self.loop_btn.set_label("🔁")
            self.loop_btn.set_tooltip_text("Repeat: off")
        # Only the icon fades when off, so the button itself still looks clickable
        icon = self.loop_btn.get_child()
        if self.loop_enabled:
            ctx.add_class("suggested-action")
            if icon: icon.set_opacity(1.0)
        else:
            ctx.remove_class("suggested-action")
            if icon: icon.set_opacity(0.6)

    def _apply_theme(self):
        """Apply dark or light mode to every window and dialog"""
        settings = Gtk.Settings.get_default()
        # Adwaita is built into GTK3 and always has both variants; many other themes don't
        settings.set_property("gtk-theme-name", "Adwaita")
        settings.set_property("gtk-application-prefer-dark-theme", self.dark_mode)
        self.theme_btn.set_label("☀️" if self.dark_mode else "🌙")
        self.theme_btn.set_tooltip_text("Switch to light mode" if self.dark_mode else "Switch to dark mode")
    
    def _toggle_theme(self, button):
        """Switch theme and remember the choice"""
        self.dark_mode = not self.dark_mode
        self._apply_theme()
        GLib.idle_add(self._refresh_lyrics_colors)   # once the new theme is in effect
        try:
            set_option("theme", "dark" if self.dark_mode else "light")
        except OSError as e:
            debug_print(f"DEBUG could not save theme: {e}")
    
    def _toggle_volume_popup(self, button):
        """Show/hide volume popover"""
        if self.volume_popover.get_visible():
            self.volume_popover.hide()
        else:
            self.volume_popover.show_all()
    
    # Popover handles hiding automatically
            self.volume_popup_visible = False
    
    def _on_volume_changed(self, scale):
        """Handle volume slider changes"""
        volume = int(scale.get_value())
        self.volume_label.set_text(f"{volume}%")
        
        if self.current_stream:
            self.current_stream.set_volume(volume)
        
        # Save shortly after the slider stops moving, not on every step of a drag
        self._cancel_timer('_volume_save_timer')
        self._volume_save_timer = GLib.timeout_add(500, self._save_volume)
    
    def _save_volume(self):
        """Write the current volume to options.txt"""
        self._volume_save_timer = None
        set_option("volume", int(self.volume_slider.get_value()))
        return False

    def on_play_pause_toggle(self, widget):
        """Smart play/pause button - plays if stopped, pauses if playing, resumes if paused"""
        if not self.is_playing:
            # Nothing is playing, so start playing
            self.on_play(widget)
        elif self.is_paused:
            # Currently paused, so resume
            self.resume_playback()
        else:
            # Currently playing, so pause
            self.pause_playback()
    
    def resume_playback(self):
        """Resume playback and update button icon"""
        if self.current_stream and self.is_playing:
            self.current_stream.resume()
            self.is_paused = False
            # Change button to show pause icon
            pause_icon = Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON)
            self.play_pause_btn.set_image(pause_icon)
            self.status_label.set_text("Resumed")
    
    def pause_playback(self):
        """Pause playback and update button icon"""
        if self.current_stream and self.is_playing:
            self.current_stream.pause()
            self.is_paused = True
            # Change button to show play/resume icon
            resume_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
            self.play_pause_btn.set_image(resume_icon)
            self.status_label.set_text("Paused")

    def on_play(self, widget):
        """Handle play button"""
        # Add safety check for treeview access
        if hasattr(self, 'treeview') and self.treeview:
            selection = self.treeview.get_selection()
            model, tree_iter = selection.get_selected()
            if tree_iter:
                track_id = model[tree_iter][0]
                self._play_track(track_id)

    def on_pause(self, widget):
        """Handle pause/resume button"""
        if self.current_stream and self.is_playing:
            if hasattr(self, 'is_paused') and self.is_paused:
                # Resume
                self.current_stream.resume()
                self.is_paused = False
                # Ensure button updates happen on main thread
                # Update pause button to show pause icon when resuming
                def restore_pause_icon():
                    pause_icon = Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON)
                    self.pause_btn.set_image(pause_icon)
                    return False
                GLib.idle_add(restore_pause_icon)
                self.status_label.set_text("Resumed")
            else:
                # Pause
                self.current_stream.pause()
                self.is_paused = True
                # Change pause button to show resume icon when paused
                resume_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
                self.play_pause_btn.set_image(resume_icon)
                self.status_label.set_text("Paused")
    
    def _play_track_from_queue(self, index):
        """Play a track from the queue at given index"""
        if 0 <= index < len(self.playback_queue):
            debug_print(f"DEBUG _play_track_from_queue: index={index}, current={self.current_queue_index}")
            
            self.current_queue_index = index
            track = self.playback_queue[index]
            
            # Update status with playlist info
            if self.active_playlist_name:
                self.status_label.set_text(
                    f"Playing: {track['title']} - {track['artist']} "
                    f"({index + 1}/{len(self.playback_queue)}) from {self.active_playlist_name}"
                )
            
            # Start from the GTK main loop (never from a worker thread: GTK is not thread-safe)
            self._cancel_timer('_queue_timer')
            
            def start_track():
                self._queue_timer = None
                self._play_track(track['id'], from_queue=True)
                return False  # run once
            
            self._queue_timer = GLib.timeout_add(100, start_track)

    def _cancel_timer(self, name):
        """Remove a pending GLib timer, if it still exists"""
        timer_id = getattr(self, name, None)
        if timer_id and GLib.main_context_default().find_source_by_id(timer_id):
            GLib.source_remove(timer_id)
        setattr(self, name, None)

    def _show_queue_dialog(self, button):
        """Show dialog with current queue"""
        if not self.playback_queue:
            return
        
        dialog = Gtk.Dialog(parent=self.window, title=f"Queue - {self.active_playlist_name}", flags=0)
        dialog.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        dialog.set_default_size(600, 400)
        
        # Add search bar at top
        search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        search_label = Gtk.Label(label="Search:")
        search_box.pack_start(search_label, False, False, 0)
        
        self.queue_search_entry = Gtk.Entry()  # Store as instance variable
        self.queue_search_entry.set_placeholder_text("Filter queue...")
        search_box.pack_start(self.queue_search_entry, True, True, 0)
        
        dialog.get_content_area().pack_start(search_box, False, False, 5)
        
        # Create treeview for queue
        store = Gtk.ListStore(str, str, str, str, str, int)  # id, title, artist, album, duration, queue index
        
        def filter_queue(search_text):
            """Fill the list with the tracks matching the search text"""
            store.clear()
            needle = search_text.lower()
            for i, track in enumerate(self.playback_queue):
                if any(needle in track[key].lower() for key in ('title', 'artist', 'album')):
                    title = f"▶ {track['title']}" if i == self.current_queue_index else track['title']
                    store.append([track['id'], title, track['artist'], track['album'],
                                  self._format_time(track['duration']), i])
        
        filter_queue("")
        self.queue_search_entry.connect("changed", lambda entry: filter_queue(entry.get_text()))
        
        treeview = Gtk.TreeView(model=store)
        for i, col_name in enumerate(["Title", "Artist", "Album", "Duration"], start=1):
            renderer = Gtk.CellRendererText()
            column = Gtk.TreeViewColumn(col_name, renderer, text=i)
            if i == 1:  # Title column - make it expand
                column.set_expand(True)
            treeview.append_column(column)
        
        scrolled_window = Gtk.ScrolledWindow()
        scrolled_window.add(treeview)
        dialog.get_content_area().pack_start(scrolled_window, True, True, 0)
        
        # Double-click to play with proper cleanup
        def on_row_activated(treeview, path, column):
            model, tree_iter = treeview.get_model(), store.get_iter(path)
            track_index = model[tree_iter][5]
            
            # Stop current playback properly before starting new track
            self.on_stop(None)  # This cleans up the current stream
            
            # Now play the selected track
            self._play_track_from_queue(track_index)
            dialog.destroy()
        
        treeview.connect("row-activated", on_row_activated)
        
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _on_stream_ended(self, stream, status):
        """GTK-thread handler for a stream whose mpv has exited by itself"""
        if stream is self.current_stream:   # ignore a stream that was already replaced or stopped
            self._on_track_finished(failed=(status != "finished"))
        return False
    
    def _on_track_finished(self, failed=False):
        """The current track has ended. Decide what plays next.
        failed means it ended because of an error: it is skipped, never repeated."""
        track_id = self.current_track_id
        from_queue = self._from_queue and bool(self.playback_queue)
        self.on_stop(None)   # clears the finished stream and resets the controls
        
        # Repeat this track: "single" always, "playlist" when no playlist is playing
        if (not failed and track_id and
                (self.loop_enabled == "single" or (self.loop_enabled == "playlist" and not from_queue))):
            debug_print("DEBUG repeating current track")
            self._play_track(track_id, from_queue=from_queue)
            return
        
        if not from_queue:
            self.status_label.set_text("Track could not be played" if failed else "Finished")
            return
        
        next_index = self.current_queue_index + 1
        if next_index < len(self.playback_queue):
            if failed:
                self.status_label.set_text("Track stopped early, playing the next one")
            self._play_track_from_queue(next_index)
            return
        
        if self.loop_enabled == "playlist" and not failed:
            # Start the playlist over (reshuffled if it was shuffled)
            if getattr(self, 'was_shuffled', False):
                import random
                random.shuffle(self.playback_queue)
            self._play_track_from_queue(0)
            return
        
        # End of the playlist
        self.status_label.set_text(f"Finished playing {self.active_playlist_name}")
        self.coming_up_btn.hide()
        self.playback_queue = []
        self.current_queue_index = -1
        self.active_playlist_name = None
        self._from_queue = False

    def on_stop(self, widget):
        """Handle stop button"""
        debug_print(f"DEBUG on_stop called, current_stream={self.current_stream}")
        self._cancel_timer('_queue_timer')
        self._play_generation += 1
        if widget is not None:
            self._playlist_request += 1  # the Stop button cancels a loading playlist too
        if self.current_stream:
            try:
                debug_print(f"DEBUG stopping stream {id(self.current_stream)}")
                self.current_stream.stop()
                debug_print(f"DEBUG stream stopped, waiting for cleanup")
            except Exception as e:
                debug_print(f"DEBUG error stopping stream: {e}")
            finally:
                self.current_stream = None
                debug_print(f"DEBUG current_stream cleared")
        
        self.is_playing = False
        self.is_paused = False
        self.seek_scale.set_value(0)
        self.time_label.set_text("0:00")
        # Update the combined play/pause button to show play icon when stopped
        play_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
        self.play_pause_btn.set_image(play_icon)
        self.stop_btn.set_sensitive(False)

    def on_seek_released(self, widget, event=None):
        """Handle seek bar release - perform the actual seek"""
        if self.current_stream and self.is_playing:
            position_percent = self.seek_scale.get_value() / 100.0
            
            total_seconds = self.current_track_duration
            
            if total_seconds > 0:
                seek_position = total_seconds * position_percent
                
                # Send seek command via mpv IPC
                self.current_stream.seek(seek_position)
    
    def update_seek_bar(self):
        """Update seek bar position periodically"""
        if self.current_stream and self.is_playing:
            # Get current position from mpv via IPC
            position = self.current_stream.get_position()
            
            debug_print(f"DEBUG update_seek_bar: is_playing={self.is_playing}, position={position}")
            
            if position is not None:
                total_seconds = self.current_track_duration
                
                if total_seconds > 0:
                    position_percent = (position / total_seconds) * 100.0
                    self.seek_scale.set_value(position_percent)
                    
                    # Update time label
                    self.update_time_label(position)
        
        # Return True to keep the timer running
        return True
    def _update_seek_ui_safe(self, position):
        """Update seek bar UI safely on main thread"""
        try:
            if position is not None and self.current_track_duration > 0:
                # Update seek bar
                self.seek_bar.set_property('fraction', 
                    min(1.0, max(0.0, position / self.current_track_duration)))
                
                # Update time labels with safe string handling
                current_time = self._format_time(position)
                total_time = self._format_time(self.current_track_duration)
                time_label_text = f"{current_time} / {total_time}"
                
                # Ensure we're not passing None to GTK
                if time_label_text and isinstance(time_label_text, str):
                    self.time_label.set_text(time_label_text)
                    
        except Exception as e:
            debug_print(f"DEBUG error in safe UI update: {e}")
        
        return False  # Don't repeat - this is called once per update
    
    def _format_time(self, seconds):
        """Format seconds as MM:SS safely"""
        try:
            if seconds is None or seconds < 0:
                return "0:00"
            mins = int(seconds // 60)
            secs = int(seconds % 60)
            return f"{mins}:{secs:02d}"
        except:
            return "0:00"
    
    def update_time_label(self):
        """Legacy method - redirect to safe version"""
        pass  # Keep for compatibility
        
        return True  # Continue calling this function
    
    def update_time_label(self, seconds):
        """Update the current time label"""
        minutes = int(seconds // 60)
        secs = int(seconds % 60)
        self.time_label.set_text(f"{minutes}:{secs:02d}")

    def show_error_dialog(self, error_message):
        """Show error dialog with copy functionality"""
        dialog = Gtk.Dialog(parent=self.window, title="Error", flags=0)
        dialog.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        
        # Error message label
        label = Gtk.Label(label=f"An error occurred:\n\n{error_message}")
        label.set_line_wrap(True)
        label.set_selectable(True)  # Allow text selection for copying
        box.pack_start(label, True, True, 0)
        
        # Copy button
        copy_btn = Gtk.Button(label="Copy to Clipboard")
        def copy_error(*args):
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(error_message, -1)
            clipboard.store()
        copy_btn.connect("clicked", copy_error)
        box.pack_start(copy_btn, False, False, 0)
        
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def on_destroy(self, widget):
        """Clean up on window close"""
        self._cancel_timer('_volume_save_timer')
        self._save_volume()
        self.on_stop(None)
        Gtk.main_quit()

    def run(self):
        """Start the GTK main loop"""
        Gtk.main()


def main():
    """Main entry point"""
    if not HAS_GTK:
        print("Error: GTK3 not available. Install with:")
        print("  sudo dnf install python3-gobject gtk3")
        sys.exit(1)
    
    app = DeezerGUI()
    app.run()

def cleanup_all_mpv():
    """Kill only the mpv processes started by this app"""
    subprocess.run(['pkill', '-f', f'mpv-ipc-{os.getpid()}-'], check=False)

if __name__ == "__main__":
    try:
        main()
    finally:
        # Always cleanup mpv processes on exit
        cleanup_all_mpv()
