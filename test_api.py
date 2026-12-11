#!/usr/bin/env python3
"""Test the Deezer API without GUI"""

import sys
from pathlib import Path

# Add current directory to path
sys.path.insert(0, str(Path(__file__).parent))

from main import DeezerAPI, OPTIONS_FILE, get_option

def test_api():
    print("=== Deezer API Test ===\n")
    
    # Load ARL
    arl = get_option("arl")
    if not arl:
        print(f"❌ No ARL found in {OPTIONS_FILE}")
        print("\nTo create it:")
        print("1. Log in to deezer.com in your browser")
        print("2. F12 → Application → Cookies → arl")
        print(f"3. Add a line to {OPTIONS_FILE} that reads: arl=<the value>")
        return False
    
    print(f"✓ ARL loaded ({len(arl)} chars)")
    
    if len(arl) < 100:
        print("⚠️  Warning: ARL seems too short (expected ~192 chars)")
    
    # Initialize API
    print("\n[1] Initializing API...")
    api = DeezerAPI(arl)
    try:
        user_data = api.init()
        print(f"  ✓ Session ID: {api.session_id[:20]}..." if api.session_id else "  ✗ No session ID")
        print(f"  ✓ API Token: {api.api_token[:20]}..." if api.api_token else "  ✗ No API token")
        print(f"  ✓ License Token: {api.license_token[:20]}..." if api.license_token else "  ✗ No license token")
        print(f"  ✓ Country: {api.country}")
        print(f"  ✓ Available formats: {', '.join(api.available_formats)}")
    except Exception as e:
        print(f"  ✗ Initialization failed: {e}")
        return False
    
    # Test search
    print("\n[2] Testing search...")
    try:
        results = api.search("daft punk", limit=5)
        print(f"  ✓ Found {len(results)} results")
        if results:
            for i, track in enumerate(results[:3]):
                print(f"    {i+1}. {track['artist']} - {track['title']} ({track['duration']}s)")
    except Exception as e:
        print(f"  ✗ Search failed: {e}")
        return False
    
    # Test track URL
    if results:
        test_track = results[0]
        print(f"\n[3] Testing stream URL for '{test_track['title']}' (ID: {test_track['id']})...")
        try:
            stream_info = api.get_track_url(test_track['id'])
            print(f"  ✓ Got stream URL ({len(stream_info['url'])} chars)")
            print(f"  ✓ Format: {stream_info['format']}")
            print(f"  ✓ BF Key: {stream_info['bf_key'].hex()}")
            print(f"  ✓ Track token: {stream_info['track_token'][:30]}...")
        except Exception as e:
            print(f"  ✗ Failed to get stream URL: {e}")
            return False
    
    # Test lyrics
    print("\n[4] Testing lyrics lookup...")
    try:
        text, source, synced = api.get_lyrics(test_track['id'], test_track['title'], test_track['artist'],
                                              test_track.get('album', ''), test_track['duration'])
        if text:
            kind = f"{len(synced)} timed lines" if synced else "plain text only"
            print(f"  ✓ Got {len(text.splitlines())} lines of lyrics from {source} ({kind})")
        else:
            print("  ⚠️  No lyrics found from any source (not fatal)")
    except Exception as e:
        print(f"  ✗ Lyrics lookup failed: {e}")
        return False
    
    print("\n=== All tests passed! ===")
    return True

if __name__ == "__main__":
    success = test_api()
    sys.exit(0 if success else 1)
