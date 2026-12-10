#!/bin/bash
# Arcobaleno 2.0 – compila, prova e installa (icona sul desktop e nel menu)
# © 2026 Edoardo Battistel
set -e
cd "$(dirname "$0")"
PY=~/Claude/Astropy/venv_compila/bin/python

echo "== 1. Autotest dallo script (senza rete) =="
"$PY" arcobaleno.py --autotest || echo "(autotest dello script non riuscito: guarda autotest_arcobaleno.txt; continuo con l'eseguibile)"

# metadati e dati di astropy (servono all'«Alta risoluzione» per leggere i FITS degli archivi)
META=""
for m in astropy numpy scipy pyerfa astropy-iers-data packaging pyyaml pillow; do
    if "$PY" -c "import importlib.metadata as im, sys; im.version(sys.argv[1])" "$m" 2>/dev/null; then
        META="$META --copy-metadata $m"
    fi
done
EXTRA=""
"$PY" -c "import erfa" 2>/dev/null && EXTRA="$EXTRA --collect-all erfa"
"$PY" -c "import astropy_iers_data" 2>/dev/null && EXTRA="$EXTRA --collect-data astropy_iers_data"

echo "== 2. Compilazione con PyInstaller (qualche minuto) =="
"$PY" -m PyInstaller --noconfirm --clean --onefile --windowed \
    --name Arcobaleno \
    --add-data "arcobaleno.png:." \
    --collect-all astropy $EXTRA $META \
    --hidden-import motore_arcobaleno \
    --hidden-import alta_risoluzione \
    --hidden-import PIL._tkinter_finder \
    --hidden-import PIL.ImageTk \
    --hidden-import scipy.ndimage \
    --exclude-module sklearn --exclude-module IPython --exclude-module pandas --exclude-module matplotlib \
    arcobaleno.py

echo "== 3. Autotest dell'eseguibile (apre la finestra per qualche secondo) =="
./dist/Arcobaleno --autotest

echo "== 4. Installazione =="
mkdir -p ~/.local/bin ~/.local/share/icons ~/.local/share/applications
cp dist/Arcobaleno ~/.local/bin/Arcobaleno
cp arcobaleno.png ~/.local/share/icons/arcobaleno.png
cat > ~/.local/share/applications/arcobaleno.desktop <<FINE
[Desktop Entry]
Type=Application
Name=Arcobaleno
Comment=Lo stesso oggetto dal radio ai raggi X (SkyView e archivi) – © 2026 Edoardo Battistel
Exec=$HOME/.local/bin/Arcobaleno
Icon=$HOME/.local/share/icons/arcobaleno.png
Terminal=false
Categories=Education;Science;Astronomy;
StartupWMClass=Arcobaleno
FINE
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
echo "Prova vera con SkyView e archivi:   ~/.local/bin/Arcobaleno --autotest-rete"
echo "(scrive autotest_arcobaleno.txt nella cartella da cui lo lanci)"
