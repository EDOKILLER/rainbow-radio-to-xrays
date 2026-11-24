<p align="center"><img src="arcobaleno.png" width="128" alt="Rainbow icon"></p>

# Rainbow

*The same object from radio waves to X-rays, aligned pixel by pixel* — original Italian name: «Arcobaleno»

Type the name of an object (M 82, Cygnus A, the Crab Nebula…) and Rainbow asks SkyView for six aligned images of the same field — radio, mid-infrared, near-infrared, visible, ultraviolet and X-rays — with the same centre, field and pixels. A slider runs through the spectrum, false-colour composites mix the bands, and a **High resolution…** button replaces the survey images with real archive data from Hubble, JWST, Spitzer, GALEX, Pan-STARRS and Chandra where they exist.

## Features

* Name resolution with NED (many Italian names are translated: *Cassiopea A*, *Nebulosa del Granchio*…)
* Six bands with automatic fall-backs (VLA FIRST/NVSS/GB6/WENSS/TGSS, WISE 22 µm, 2MASS K, DSS2 red, GALEX/Swift UVOT, ROSAT/Swift XRT)
* Time-outs, at most two requests at a time and polite retries when SkyView is overloaded; *Retry missing* button
* High-resolution mode: table of archive files with size and coverage, reprojection onto the SkyView grid, temporary files deleted afterwards
* Exports PNG images, an MP4 video through the spectrum and a `scarica_fits.sh` script to download the original FITS

> **Language note.** The interface is in **Italian** (large, adjustable text); plots, PDF/PNG cards and scientific output are in **English**. Code comments are in Italian. The original Italian guide is [`LEGGIMI.txt`](LEGGIMI.txt).

**Version:** 2.1 (2026-11-11). **Status:** Stable: 2.1 built and installed, network self-test passed (M 82: 6/6 SkyView bands, 25 archive files).

## Quick start

Requirements: Python 3.10+ (tested with Python 3.14 on Ubuntu) with `tkinter` (Ubuntu: `sudo apt install python3-tk`).

```bash
git clone https://github.com/EDOKILLER/rainbow-radio-to-xrays.git
cd rainbow-radio-to-xrays
python3 -m pip install -r requirements.txt

python3 arcobaleno.py --autotest        # add --autotest-rete for the network test
python3 arcobaleno.py        # opens the window
```

### Standalone executable

`bash crea_eseguibile.sh` builds a single-file executable with PyInstaller in a temporary virtual environment, runs the self-test, and adds the program with its icon to the application menu and the desktop (first time on GNOME: right-click → *Allow launching*).

The build scripts were written for the author's machine: check the paths at the top before running them.

## Data sources and acknowledgements

Data are downloaded at run time from public services. If you publish results, please follow their acknowledgement policies:

* [NASA/GSFC SkyView virtual observatory](https://skyview.gsfc.nasa.gov/)
* [NASA/IPAC Extragalactic Database](https://ned.ipac.caltech.edu/)
* [Mikulski Archive for Space Telescopes (STScI): Hubble, JWST, Kepler, TESS, GALEX, Pan-STARRS](https://archive.stsci.edu/)
* [NASA High Energy Astrophysics Science Archive Research Center](https://heasarc.gsfc.nasa.gov/)
* [Chandra Data Archive](https://cxc.harvard.edu/cda/)

This project is independent and not endorsed by any of these institutions.

## License

Code: [BSD 3-Clause](LICENSE) © 2026 Edoardo Battistel. You can use, modify and redistribute it, also commercially, as long as you keep the copyright notice; the author's name may not be used to promote derived works without permission. If you use it in research, see [`CITATION.cff`](CITATION.cff).

---
Part of a series of astronomy programs by Edoardo Battistel — see also [X-rays from Black Holes](https://github.com/EDOKILLER/x-rays-from-black-holes) and the other repositories on [this profile](https://github.com/EDOKILLER?tab=repositories).
