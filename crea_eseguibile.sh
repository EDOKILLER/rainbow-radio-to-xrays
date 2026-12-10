#!/bin/bash
# Arcobaleno 1.2 – compila, prova e installa (icona sul desktop e nel menu)
# © 2026 Edoardo Battistel
set -e
cd "$(dirname "$0")"
VENV=~/Claude/Astropy/venv_compila/bin/python

echo "== 1. Autotest dallo script (senza rete) =="
python3 arcobaleno.py --autotest || echo "(autotest dello script non riuscito – forse manca python3-pil.imagetk: continuo con l'eseguibile)"

echo "== 2. Compilazione con PyInstaller =="
"$VENV" -m PyInstaller --noconfirm --onefile --windowed \
    --name Arcobaleno \
    --hidden-import PIL._tkinter_finder \
    --add-data "arcobaleno.png:." \
    arcobaleno.py

echo "== 3. Autotest dell'eseguibile (apre la finestra per qualche secondo) =="
./dist/Arcobaleno --autotest

echo "== 4. Installazione =="
mkdir -p ~/.local/bin ~/.local/share/icons ~/.local/share/applications
cp dist/Arcobaleno ~/.local/bin/Arcobaleno
cp arcobaleno.png ~/.local/share/icons/arcobaleno.png
cat > ~/.local/share/applications/arcobaleno.desktop <<EOF
[Desktop Entry]
Type=Application
Name=Arcobaleno
Comment=Lo stesso oggetto dal radio ai raggi X (SkyView) – © 2026 Edoardo Battistel
Exec=$HOME/.local/bin/Arcobaleno
Icon=$HOME/.local/share/icons/arcobaleno.png
Terminal=false
Categories=Education;Science;Astronomy;
StartupWMClass=Arcobaleno
EOF
chmod +x ~/.local/share/applications/arcobaleno.desktop
SCRIVANIA="$(xdg-user-dir DESKTOP 2>/dev/null || echo ~/Scrivania)"
if [ -d "$SCRIVANIA" ]; then
    cp ~/.local/share/applications/arcobaleno.desktop "$SCRIVANIA/arcobaleno.desktop"
    chmod +x "$SCRIVANIA/arcobaleno.desktop"
    gio set "$SCRIVANIA/arcobaleno.desktop" metadata::trusted true 2>/dev/null || true
fi
update-desktop-database ~/.local/share/applications 2>/dev/null || true

echo
echo "Fatto. Arcobaleno è nel menu e sul desktop."
echo "Prova vera con SkyView:   ~/.local/bin/Arcobaleno --autotest-rete"
echo "(scrive autotest_arcobaleno.txt nella cartella da cui lo lanci)"
