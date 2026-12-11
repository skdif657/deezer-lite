#!/bin/bash
set -e

echo "=== Deezer Premium Lite Installer ==="
echo

# Detect package manager
if command -v apt-get &> /dev/null; then
    PKG_MGR="apt"
elif command -v dnf &> /dev/null; then
    PKG_MGR="dnf"
elif command -v pacman &> /dev/null; then
    PKG_MGR="pacman"
else
    echo "Warning: Unknown package manager. You may need to install dependencies manually."
    PKG_MGR="unknown"
fi

echo "[1/3] Installing system dependencies..."

# Install Python and pip if needed
if ! command -v python3 &> /dev/null; then
    echo "  Installing python3..."
    case $PKG_MGR in
        apt) sudo apt-get install -y python3 python3-pip ;;
        dnf) sudo dnf install -y python3 python3-pip ;;
        pacman) sudo pacman -S --noconfirm python python-pip ;;
    esac
fi

# Install GTK bindings
echo "  Installing GTK3 bindings..."
case $PKG_MGR in
    apt)
        # Try different package names for different Ubuntu/Debian versions
        sudo apt-get install -y python3-gi gir1.2-gtk-3.0 2>/dev/null || \
        sudo apt-get install -y python3-gi-cairo python3-gi 2>/dev/null || \
        echo "  Warning: Could not install GTK via apt. Try: sudo apt install python3-gi gir1.2-gtk-3.0"
        ;;
    dnf)
        # Fedora/RHEL package names
        sudo dnf install -y python3-gobject gtk3 2>/dev/null || \
        echo "  Warning: Could not install GTK via dnf. Try: sudo dnf install python3-gobject gtk3"
        ;;
    pacman)
        sudo pacman -S --noconfirm python-gobject gtk3 2>/dev/null || \
        echo "  Warning: Could not install GTK via pacman. Try: sudo pacman -S python-gobject gtk3"
        ;;
esac

# Install mpv for audio playback
echo "  Installing mpv..."
case $PKG_MGR in
    apt) sudo apt-get install -y mpv ;;
    dnf) sudo dnf install -y mpv ;;
    pacman) sudo pacman -S --noconfirm mpv ;;
esac

echo "[2/3] Installing Python dependencies..."
pip3 install -r requirements.txt --break-system-packages 2>/dev/null || \
pip3 install -r requirements.txt 2>/dev/null || \
pip install -r requirements.txt

echo "[3/3] Creating desktop launcher..."
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/deezer-lite.desktop << EOF
[Desktop Entry]
Name=Deezer Premium Lite
Comment=Lightweight Deezer player with premium unlocked
Exec=$(pwd)/main.py
Icon=audio-x-generic
Terminal=false
Type=Application
Categories=Audio;Music;Player;AudioVideo;
EOF

echo
echo "=== Installation Complete! ==="
echo
echo "To run the app:"
echo "  ./main.py"
echo
echo "Or find 'Deezer Premium Lite' in your application menu."
echo
echo "First run will ask for your ARL cookie from deezer.com"
