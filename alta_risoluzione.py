# -*- coding: utf-8 -*-
"""
Arcobaleno 2.1 – «Alta risoluzione».

Dopo lo scaricamento da SkyView, cerca negli archivi veri immagini migliori dello
stesso campo, banda per banda:
  - MAST (chiamato direttamente, come fa «Prima e dopo»): Hubble, JWST, GALEX,
    Spitzer, Pan-STARRS;
  - HEASARC: Chandra ACIS (immagine «cntr_img2» di ogni osservazione).
Ogni file viene assegnato alla sua banda in base alla lunghezza d'onda; per ognuno
si calcola quanta parte del campo copre. L'utente sceglie cosa scaricare (vede la
dimensione); i file vanno in una cartella temporanea, vengono riproiettati sulla
griglia di SkyView (stesso centro, campo e pixel), uniti tra loro e completati con
SkyView (adattato in luminosità) dove l'alta risoluzione non arriva. Poi i FITS
vengono cancellati.

Parti riprese: lettura delle impronte (s_region) da «Ricerca archivi FITS» 1.11;
API di MAST, HEASARC, lettura delle immagini, griglia TAN e riproiezione da
«Prima e dopo» 1.10.

© 2026 Edoardo Battistel
"""
import concurrent.futures as cf
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings

import numpy as np

try:
    from scipy import ndimage as ndi
except Exception:  # pragma: no cover
    ndi = None

import motore_arcobaleno as M

UA = {"User-Agent": M.AGENTE}
URL_MAST = "https://mast.stsci.edu/api/v0/invoke"
URL_MAST_FILE = "https://mast.stsci.edu/api/v0.1/Download/file?uri="
URL_HEASARC_TAP = "https://heasarc.gsfc.nasa.gov/xamin/vo/tap/sync"
URL_CHANDRA_FTP = "https://heasarc.gsfc.nasa.gov/FTP/chandra/data/byobsid/{d}/{obsid}/primary/"
FORMATI_HEASARC = ["votable", "csv", None]
_formato_heasarc = [None]

TIMEOUT_DOMANDA = 90           # interrogazioni (elenchi)
TIMEOUT_PACCHETTO = 90         # download: tempo massimo senza ricevere niente
MAX_PER_BANDA = 6              # candidati mostrati per banda
MAX_PRODOTTI = 36              # osservazioni MAST di cui si chiede l'elenco dei file
COLLEZIONI = {"HST": "Hubble", "JWST": "JWST", "GALEX": "GALEX", "SPITZER_SHA": "Spitzer", "PS1": "Pan-STARRS"}
PRIORITA = {"JWST": 6, "Hubble": 5, "Chandra": 5, "Spitzer": 3, "Pan-STARRS": 3, "GALEX": 2}
MJD_0 = dt.datetime(1858, 11, 17, tzinfo=dt.timezone.utc)
DTYPE = np.float32


class Annullato(M.Annullato):
    pass


# =============================================================================
# Rete
# =============================================================================
def _controlla(annulla):
    if annulla is not None and annulla.is_set():
        raise M.Annullato()


def scarica_byte(url, timeout=TIMEOUT_DOMANDA, dati=None, annulla=None, max_byte=None):
    req = urllib.request.Request(url, data=dati, headers=dict(
        UA, **({"Content-Type": "application/x-www-form-urlencoded"} if dati is not None else {})))
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=min(timeout, 60)) as f:
        parti, n = [], 0
        while True:
            _controlla(annulla)
            if time.time() - t0 > timeout:
                raise TimeoutError(f"più di {timeout} s per {url.split('?')[0]}")
            b = f.read(256 * 1024)
            if not b:
                break
            parti.append(b)
            n += len(b)
            if max_byte and n > max_byte:
                raise ValueError("risposta troppo grande")
    return b"".join(parti)


def mast(servizio, parametri, annulla=None, pagine=5000):
    """Richiesta all'API di MAST (POST, JSON); aspetta se la risposta è «EXECUTING»."""
    req = {"service": servizio, "params": parametri, "format": "json", "pagesize": pagine, "page": 1,
           "removenullcolumns": True}
    dati = urllib.parse.urlencode({"request": json.dumps(req)}).encode()
    for _ in range(12):
        b = scarica_byte(URL_MAST, 120, dati=dati, annulla=annulla)
        r = json.loads(b.decode("utf-8", "replace"))
        if r.get("status") in ("COMPLETE", None) and "data" in r:
            return r["data"]
        if r.get("status") == "ERROR":
            raise ValueError("MAST: " + str(r.get("msg", ""))[:200])
        M._dormi(5, annulla)
    raise TimeoutError("MAST non ha finito la ricerca in un minuto")


def _leggi_votable(b):
    """VOTable in testo (TABLEDATA) o binaria (BINARY/BINARY2, letta con astropy)."""
    import xml.etree.ElementTree as ET
    campi, righe, binaria = [], [], False
    for _, el in ET.iterparse(io.BytesIO(b), events=("end",)):
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "FIELD":
            campi.append((el.get("name") or "").lower())
        elif tag == "TR":
            righe.append(dict(zip(campi, [(td.text or "").strip() for td in el])))
            el.clear()
        elif tag in ("BINARY", "BINARY2"):
            binaria = True
        elif tag == "INFO" and el.get("value", "").upper() == "ERROR":
            raise ValueError("errore di HEASARC: " + (el.text or "")[:200])
    if binaria and not righe:
        from astropy.io.votable import parse_single_table
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            t = parse_single_table(io.BytesIO(b)).to_table()
        for r in t:
            d = {}
            for c in t.colnames:
                v = r[c]
                if hasattr(v, "mask") and v.mask:
                    v = ""
                elif isinstance(v, bytes):
                    v = v.decode("utf-8", "replace")
                d[c.lower()] = str(v).strip()
            righe.append(d)
    return righe


def interroga_heasarc(query, annulla=None):
    """ADQL al TAP di HEASARC: prova più formati (il 10/11 rifiutava csv)."""
    ultimo = None
    ok = _formato_heasarc[0]
    for fmt in ([ok] if ok is not None else []) + [f for f in FORMATI_HEASARC if f != ok]:
        par = {"REQUEST": "doQuery", "LANG": "ADQL", "QUERY": query, "MAXREC": "2000"}
        if fmt:
            par.update(FORMAT=fmt, RESPONSEFORMAT=fmt)
        try:
            b = scarica_byte(URL_HEASARC_TAP + "?" + urllib.parse.urlencode(par), 90, annulla=annulla)
            testa = b[:3000].lstrip()
            if b"<VOTABLE" in testa or testa.startswith(b"<?xml"):
                righe = _leggi_votable(b)
            elif testa.startswith(b"<"):
                raise ValueError("risposta di HEASARC non valida (HTML)")
            else:
                import csv
                testo = b.decode("utf-8", "replace")
                if "unsupported" in testo[:300].lower() or "error" in testo[:120].lower():
                    raise ValueError(testo[:200])
                r = csv.reader(io.StringIO(testo))
                campi = [c.strip().lower() for c in next(r, [])]
                righe = [dict(zip(campi, [v.strip() for v in x])) for x in r if x]
        except M.Annullato:
            raise
        except (ValueError, urllib.error.HTTPError) as e:
            ultimo = e
            continue
        _formato_heasarc[0] = fmt
        return righe
    raise ultimo or ValueError("HEASARC non risponde")


# =============================================================================
# Impronte (da Ricerca archivi FITS)
# =============================================================================
_PAROLE_FORME = {"POLYGON", "CIRCLE", "BOX", "POSITION"}


def leggi_s_region(testo):
    if testo is None:
        return []
    testo = str(testo).strip()
    if not testo or testo.lower() in ("none", "nan", "--") or testo.startswith(("{", "<")):
        return []
    testo = re.sub(r"[(),']", " ", testo)
    forme, corrente = [], None
    for tok in testo.split():
        su = tok.upper()
        if su in _PAROLE_FORME:
            corrente = (su, [])
            forme.append(corrente)
            continue
        try:
            v = float(tok)
        except ValueError:
            continue
        if corrente is not None:
            corrente[1].append(v)
    return [(t, n) for t, n in forme if n]


def _proietta(ra, dec, ra0, dec0):
    a, d, a0, d0 = map(math.radians, (ra, dec, ra0, dec0))
    cosc = math.sin(d0) * math.sin(d) + math.cos(d0) * math.cos(d) * math.cos(a - a0)
    if cosc <= 0:
        return None
    x = math.cos(d) * math.sin(a - a0) / cosc
    y = (math.cos(d0) * math.sin(d) - math.sin(d0) * math.cos(d) * math.cos(a - a0)) / cosc
    return math.degrees(x), math.degrees(y)


def separazione_deg(ra1, dec1, ra2, dec2):
    a1, d1, a2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    s = math.sin((d2 - d1) / 2) ** 2 + math.cos(d1) * math.cos(d2) * math.sin((a2 - a1) / 2) ** 2
    return math.degrees(2 * math.asin(min(1.0, math.sqrt(s))))


def _punto_in_poligono(vertici):
    dentro = False
    n = len(vertici)
    for i in range(n):
        x1, y1 = vertici[i]
        x2, y2 = vertici[(i + 1) % n]
        if (y1 > 0) != (y2 > 0):
            xc = x1 + (0 - y1) * (x2 - x1) / (y2 - y1)
            if xc > 0:
                dentro = not dentro
    return dentro


def contiene_punto(forme, ra, dec):
    if not forme:
        return None
    determinato = False
    for tipo, n in forme:
        if tipo == "CIRCLE" and len(n) >= 3:
            determinato = True
            if separazione_deg(ra, dec, n[0], n[1]) <= n[2]:
                return True
        elif tipo == "BOX" and len(n) >= 4:
            p = _proietta(ra, dec, n[0], n[1])
            determinato = True
            if p and abs(p[0]) <= n[2] / 2 and abs(p[1]) <= n[3] / 2:
                return True
        elif tipo == "POLYGON" and len(n) >= 6:
            vertici = []
            for i in range(0, len(n) - 1, 2):
                p = _proietta(n[i], n[i + 1], ra, dec)
                if p is None:
                    vertici = []
                    break
                vertici.append(p)
            if len(vertici) >= 3:
                determinato = True
                if _punto_in_poligono(vertici):
                    return True
    return False if determinato else None


# =============================================================================
# Griglia di SkyView (TAN, Nord in alto, Est a sinistra) – da «Prima e dopo»
# =============================================================================
class Griglia:
    """Pixel 0-based con origine in BASSO a sinistra (dati[y, x]) come nei FITS."""

    def __init__(self, ra0, dec0, scala_arcsec, n):
        self.ra0, self.dec0 = float(ra0), float(dec0)
        self.scala = float(scala_arcsec)
        self.n = int(n)
        self.c = (self.n - 1) / 2.0
        self._s = math.radians(self.scala / 3600.0)

    @classmethod
    def da_risultato(cls, ris):
        return cls(ris.ra, ris.dec, ris.pixel_arcsec, ris.pixel)

    def pix2world(self, x, y):
        xi = -(np.asarray(x, float) - self.c) * self._s
        eta = (np.asarray(y, float) - self.c) * self._s
        a0, d0 = math.radians(self.ra0), math.radians(self.dec0)
        rho = np.hypot(xi, eta)
        cc = np.arctan(rho)
        with np.errstate(invalid="ignore", divide="ignore"):
            q = np.where(rho > 0, eta * np.sin(cc) * math.cos(d0) / np.where(rho > 0, rho, 1), 0.0)
            dec = np.arcsin(np.clip(np.cos(cc) * math.sin(d0) + q, -1, 1))
        ra = a0 + np.arctan2(xi * np.sin(cc), rho * math.cos(d0) * np.cos(cc) - eta * math.sin(d0) * np.sin(cc))
        return np.degrees(ra) % 360.0, np.degrees(dec)

    def punti_campione(self, k=21):
        """k×k punti regolari del campo (per stimare la copertura di un'impronta)."""
        t = np.linspace(0, self.n - 1, k)
        xs, ys = np.meshgrid(t, t)
        return self.pix2world(xs.ravel(), ys.ravel())


def copertura(forme, griglia, punti=None):
    """Frazione del campo dentro l'impronta (None se l'impronta non è leggibile)."""
    if not forme:
        return None
    ra, dec = punti if punti is not None else griglia.punti_campione()
    dentro = [contiene_punto(forme, float(a), float(d)) for a, d in zip(ra, dec)]
    if all(x is None for x in dentro):
        return None
    return float(np.mean([bool(x) for x in dentro]))


# =============================================================================
# Bande: dalla lunghezza d'onda alla banda di Arcobaleno
# =============================================================================
def banda_da_lunghezza(um):
    if um is None or not math.isfinite(um):
        return None
    if 0.10 <= um < 0.40:
        return "uv"
    if 0.40 <= um < 0.90:
        return "visibile"
    if 0.90 <= um < 5.5:
        return "ir_vicino"
    if 5.5 <= um < 40:
        return "ir_medio"
    return None


def lunghezza_um(em_min, em_max):
    """Lunghezza d'onda centrale in µm. MAST (CAOM) dà em_min/em_max in nanometri,
    ObsCore in metri: si riconosce l'unità dal valore (luce da 1 nm a 1 mm)."""
    a, b = _f(em_min), _f(em_max)
    if a is None or b is None:
        return None
    m = (a + b) / 2
    if m <= 0:
        return None
    if m < 1e-3:            # metri (5e-7 = 0,5 µm)
        return m * 1e6
    if m < 1e7:             # nanometri (550 = 0,55 µm)
        return m / 1000.0
    return None


def _conta(scarti, motivo):
    scarti[motivo] = scarti.get(motivo, 0) + 1


def _testo_scarti(scarti):
    return ", ".join(f"{n} {m}" for m, n in sorted(scarti.items(), key=lambda x: -x[1])[:8])


def testo_lunghezza(um):
    if um >= 1:
        return f"{um:.1f} µm".replace(".", ",")
    return f"{um:.2f} µm".replace(".", ",")


def _filtro_pulito(f):
    f = str(f or "").upper().replace(" ", "")
    parti = [x for x in re.split(r"[;,]", f) if x and x not in ("CLEAR", "CLEARP", "N/A", "DETECTION")]
    return ";".join(parti) or f


def _f(v, d=None):
    try:
        x = float(v)
        return x if math.isfinite(x) else d
    except (TypeError, ValueError):
        return d


def _data_mjd(v):
    x = _f(v)
    if x is None:
        return ""
    try:
        return (MJD_0 + dt.timedelta(days=x)).strftime("%Y-%m-%d")
    except OverflowError:
        return ""


def formatta_dimensione(n):
    if n is None:
        return "?"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB".replace(".", ",")
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB"
    return f"{max(n / 1024, 1):.0f} kB"


# =============================================================================
# Ricerca dei candidati
# =============================================================================
def _candidato(**k):
    base = dict(banda=None, telescopio="", strumento="", filtro="", um=None, lunghezza="", copertura=None,
                contiene=None, dimensione=None, data="", esposizione=0.0, livello=0, obsid="", obs_id="",
                tipo="mast", url="", nome_file="", punteggio=0.0, scelto=False, nota="")
    base.update(k)
    return base


ESCLUSI = ("wht", "unc", "_err", "_exp", "ctx", "_cov", "rms", "_var", "mask", "_cat", "segm", "bkg", "psf",
           "_flt", "_flc", "_raw", "_cal.", "_crf", "_rate", "_asn", "_spt", "_jif", "_jit", "_trl", "x1d",
           "s2d", "preview", "_total_", "-skybg", "-flags", "-rrhr", "-cnt", ".wt.", ".mask.", ".num.", ".exp.",
           ".expwt.", "_unc", "_std", "_cvg")


def _punti_prodotto(nome):
    n = nome.lower()
    if any(e in n for e in ESCLUSI):
        return None
    if not (n.endswith(".fits") or n.endswith(".fits.gz") or n.endswith(".fit")):
        return None
    for i, s in enumerate(("_drc.fits", "_drz.fits", "_i2d.fits", "-int.fits", "_maic.fits", "maic.fits",
                           ".unconv.fits", "_sci.fits")):
        if s in n:
            return 10 - i
    return 0


def scegli_prodotto(prodotti):
    """Il file combinato migliore di un'osservazione (drc/drz/i2d/int/maic…)."""
    cand = []
    for p in prodotti:
        nome = str(p.get("productFilename", ""))
        uri = p.get("dataURI", "")
        if not uri or not nome:
            continue
        if str(p.get("productType", "SCIENCE")).upper() not in ("SCIENCE", ""):
            continue
        pt = _punti_prodotto(nome)
        if pt is None:
            continue
        cand.append((pt, int(_f(p.get("calib_level"), 0) or 0), _f(p.get("size"), 0) or 0, nome, uri))
    if not cand:
        return None
    cand.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)
    pt, liv, dim, nome, uri = cand[0]
    return dict(nome=nome, uri=uri, dimensione=int(dim) if dim else None)


def url_da_uri(uri):
    uri = str(uri)
    if uri.startswith(("http://", "https://")):
        return uri.replace("http://", "https://", 1)
    return URL_MAST_FILE + urllib.parse.quote(uri, safe=":/")


def cerca_mast(ris, griglia, avviso, annulla):
    raggio = min(ris.campo_arcmin / 60.0 / 2.0, 0.25)
    avviso(f"MAST: cerco immagini entro {raggio * 60:.1f}′ (Hubble, JWST, GALEX, Spitzer, Pan-STARRS)…")
    righe = mast("Mast.Caom.Cone", {"ra": ris.ra, "dec": ris.dec, "radius": raggio}, annulla)
    avviso(f"MAST: {len(righe)} osservazioni nel cono")
    if righe:
        r0 = righe[0]
        avviso("MAST, esempio: " + ", ".join(f"{k}={str(r0.get(k))[:40]}" for k in (
            "obs_collection", "dataproduct_type", "intentType", "dataRights", "calib_level", "em_min", "em_max",
            "instrument_name", "filters") if k in r0) + f"; s_region={str(r0.get('s_region'))[:60]}")
    oggi = (dt.datetime.now(dt.timezone.utc) - MJD_0).total_seconds() / 86400
    punti = griglia.punti_campione()
    out, scarti = [], {}
    for r in righe:
        coll = str(r.get("obs_collection", "")).upper()
        if coll not in COLLEZIONI:
            _conta(scarti, f"collezione {coll or '?'}")
            continue
        if str(r.get("dataproduct_type", "")).lower() != "image":
            _conta(scarti, "non immagine")
            continue
        if str(r.get("intentType", "science")).lower() not in ("science", ""):
            _conta(scarti, "calibrazione")
            continue
        if str(r.get("dataRights", "PUBLIC")).upper() not in ("PUBLIC", ""):
            _conta(scarti, "riservata")
            continue
        if (_f(r.get("t_obs_release"), 0) or 0) > oggi:
            _conta(scarti, "non ancora rilasciata")
            continue
        strum = str(r.get("instrument_name", ""))
        if any(x in strum.upper() for x in ("STIS", "NICMOS", "FOC", "FGS", "COS", "NIRSPEC", "FOS", "HSP", "GHRS")):
            _conta(scarti, f"strumento {strum.split('/')[0]}")
            continue
        liv = int(_f(r.get("calib_level"), 0) or 0)
        if coll in ("HST", "JWST") and liv < 3:
            _conta(scarti, f"livello {liv}")
            continue
        um = lunghezza_um(r.get("em_min"), r.get("em_max"))
        if um is None:
            _conta(scarti, "lunghezza d'onda mancante")
            continue
        banda = banda_da_lunghezza(um)
        if banda is None:
            _conta(scarti, f"fuori dalle bande ({testo_lunghezza(um)})" if um < 1000 else "fuori dalle bande")
            continue
        forme = leggi_s_region(r.get("s_region"))
        cop = copertura(forme, griglia, punti)
        cont = contiene_punto(forme, ris.ra, ris.dec)
        if cop is not None and cop < 0.01:
            _conta(scarti, "copre meno dell'1% del campo")
            continue
        if cop is None and cont is False:
            _conta(scarti, "impronta fuori dal campo")
            continue
        tel = COLLEZIONI[coll]
        out.append(_candidato(
            banda=banda, telescopio=tel, strumento=strum, filtro=_filtro_pulito(r.get("filters")), um=um,
            lunghezza=testo_lunghezza(um), copertura=cop, contiene=cont, data=_data_mjd(r.get("t_min")),
            esposizione=_f(r.get("t_exptime"), 0) or 0, livello=liv, obsid=str(r.get("obsid", "")),
            obs_id=str(r.get("obs_id", "")), tipo="mast", url=str(r.get("dataURL", ""))))
    avviso(f"MAST: {len(out)} immagini utili" + (f"; scartate: {_testo_scarti(scarti)}" if scarti else ""))
    return out


def cerca_chandra(ris, griglia, avviso, annulla):
    avviso("HEASARC: cerco osservazioni Chandra ACIS…")
    r_deg = min(ris.campo_arcmin / 60.0 / 2.0, 0.15)
    dove = f"CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {ris.ra:.5f}, {ris.dec:.5f}, {r_deg:.4f})) = 1"
    righe = interroga_heasarc("SELECT * FROM chanmaster WHERE " + dove, annulla)
    avviso(f"HEASARC: {len(righe)} osservazioni Chandra nel cerchio (formato {_formato_heasarc[0] or 'predefinito'})")
    if righe:
        r0 = righe[0]
        avviso("HEASARC, esempio: " + ", ".join(f"{k}={str(r0.get(k))[:25]}" for k in (
            "obsid", "datalinkid", "detector", "instrument", "grating", "status", "ra", "dec", "exposure") if k in r0))
    punti = griglia.punti_campione()
    out, scarti = [], {}
    for r in righe:
        det = (r.get("detector") or r.get("instrument") or r.get("instrume") or "").upper()
        gr = (r.get("grating") or "NONE").upper()
        stato = (r.get("status") or "archived").lower()
        if "ACIS" not in det:
            _conta(scarti, f"non ACIS ({det or 'vuoto'})")
            continue
        if gr not in ("NONE", "NULL", "N/A", "NO", ""):
            _conta(scarti, f"reticolo {gr}")
            continue
        if stato in ("scheduled", "unobserved", "canceled", "cancelled", "untriggered", "observed"):
            _conta(scarti, f"stato {stato}")
            continue
        try:
            obsid = int(float(r.get("obsid") or r.get("obs_id") or r.get("datalinkid")))
        except (TypeError, ValueError):
            _conta(scarti, "obsid illeggibile")
            continue
        ra_o, dec_o = _f(r.get("ra")), _f(r.get("dec"))
        if ra_o is None or dec_o is None:
            _conta(scarti, "coordinate mancanti")
            continue
        # «cntr_img2»: 1024 × 1024 pixel da 0,492″ centrati sul puntamento (≈ 8,4′)
        lato = 1024 * 0.492 / 3600
        forme = [("BOX", [ra_o, dec_o, lato, lato])]
        cop = copertura(forme, griglia, punti)
        if not cop or cop < 0.02:
            _conta(scarti, "fuori dal campo")
            continue
        t = _f(r.get("time") or r.get("start_date"))
        out.append(_candidato(
            banda="x", telescopio="Chandra", strumento=det, filtro="0,5–7 keV", um=None, lunghezza="0,5–7 keV",
            copertura=cop, contiene=contiene_punto(forme, ris.ra, ris.dec),
            data=_data_mjd(t) if t and 40000 < t < 80000 else "", esposizione=_f(r.get("exposure"), 0) or 0,
            livello=3, obsid=str(obsid), tipo="chandra", dimensione=4_300_000, nota="dimensione stimata",
            nome_file=f"chandra_{obsid}_cntr_img2.fits"))
    avviso(f"HEASARC: {len(out)} osservazioni Chandra utili" + (f"; scartate: {_testo_scarti(scarti)}" if scarti else ""))
    return out


def _punteggio(c):
    cop = c["copertura"] if c["copertura"] is not None else 0.3
    esp = math.log10(max(c["esposizione"], 1.0))
    return PRIORITA.get(c["telescopio"], 1) * 10 + cop * 25 + esp + (5 if c.get("contiene") else 0)


def cerca_candidati(ris, avviso=print, annulla=None):
    """Tutti i candidati, già ordinati e con la dimensione del file. Restituisce {banda: [candidati]}."""
    if ris.ra is None:
        raise ValueError("manca il centro del campo: scarica prima da SkyView")
    griglia = Griglia.da_risultato(ris)
    tutti, errori = [], []
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        fut = {ex.submit(cerca_mast, ris, griglia, avviso, annulla): "MAST",
               ex.submit(cerca_chandra, ris, griglia, avviso, annulla): "HEASARC"}
        for f in cf.as_completed(fut):
            try:
                tutti += f.result()
            except M.Annullato:
                raise
            except Exception as e:
                errori.append(fut[f])
                avviso(f"{fut[f]}: non risponde ({type(e).__name__}: {str(e)[:120]})")
    _controlla(annulla)
    for c in tutti:
        c["punteggio"] = _punteggio(c)
    # un solo candidato per (banda, telescopio, strumento, filtro): il migliore
    migliori = {}
    for c in tutti:
        k = (c["banda"], c["telescopio"], c["strumento"].split("/")[0], c["filtro"])
        if k not in migliori or c["punteggio"] > migliori[k]["punteggio"]:
            migliori[k] = c
    per_banda = {}
    for c in sorted(migliori.values(), key=lambda c: -c["punteggio"]):
        per_banda.setdefault(c["banda"], []).append(c)
    # i più promettenti: chiedo a MAST l'elenco dei file (per nome e dimensione)
    da_chiedere = []
    for b, lista in per_banda.items():
        per_banda[b] = lista[:MAX_PER_BANDA + 3]
        da_chiedere += [c for c in per_banda[b] if c["tipo"] == "mast"]
    da_chiedere = da_chiedere[:MAX_PRODOTTI]
    if da_chiedere:
        avviso(f"MAST: leggo nomi e dimensioni dei file di {len(da_chiedere)} osservazioni…")

    def prodotto(c):
        _controlla(annulla)
        if c["telescopio"] == "Pan-STARRS" and c["url"].startswith("http"):
            nome = c["url"].split("/")[-1]
            return c, dict(nome=nome, uri=c["url"], dimensione=None)
        return c, scegli_prodotto(mast("Mast.Caom.Products", {"obsid": c["obsid"]}, annulla))

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for f in cf.as_completed([ex.submit(prodotto, c) for c in da_chiedere]):
            try:
                c, p = f.result()
            except M.Annullato:
                raise
            except Exception as e:
                avviso(f"MAST: elenco dei file non disponibile ({type(e).__name__})")
                continue
            if p:
                c["url"], c["nome_file"], c["dimensione"] = url_da_uri(p["uri"]), p["nome"], p["dimensione"]
            else:
                c["url"] = ""
    for b in list(per_banda):
        per_banda[b] = [c for c in per_banda[b] if c["tipo"] == "chandra" or (c["url"] and c["nome_file"])]
        per_banda[b] = per_banda[b][:MAX_PER_BANDA]
        if per_banda[b]:
            per_banda[b][0]["scelto"] = True        # proposto; l'utente decide
        else:
            del per_banda[b]
    n = sum(len(v) for v in per_banda.values())
    avviso(f"Alta risoluzione: {n} file possibili in {len(per_banda)} bande"
           + (f" (non hanno risposto: {', '.join(errori)})" if errori else ""))
    return per_banda


# =============================================================================
# Download (cartella temporanea), lettura, riproiezione
# =============================================================================
def scarica_file(url, dest, avviso=print, annulla=None, progresso=None, dimensione=None):
    """Scarica in 'dest' a pezzi; si ferma se per TIMEOUT_PACCHETTO s non arriva niente."""
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT_PACCHETTO) as f, open(dest, "wb") as out:
        totale = int(f.headers.get("Content-Length") or 0) or (dimensione or 0)
        n = 0
        while True:
            _controlla(annulla)
            b = f.read(1024 * 1024)
            if not b:
                break
            out.write(b)
            n += len(b)
            if progresso:
                progresso(n, totale)
    with open(dest, "rb") as g:
        testa = g.read(10)
    if testa[:2] == b"\x1f\x8b":
        nuovo = dest + ".fits"
        with gzip.open(dest, "rb") as src, open(nuovo, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        os.remove(dest)
        os.replace(nuovo, dest)
        with open(dest, "rb") as g:
            testa = g.read(10)
    if not testa.startswith(b"SIMPLE"):
        with open(dest, "rb") as g:
            t = g.read(300).decode("utf-8", "replace")
        raise ValueError("l'archivio non ha mandato un FITS: «" + " ".join(re.sub(r"<[^>]+>", " ", t).split())[:120] + "»")
    return n


def url_chandra(obsid, annulla=None):
    obsid = int(obsid)
    base = URL_CHANDRA_FTP.format(d=obsid % 10, obsid=obsid)
    indice = scarica_byte(base, TIMEOUT_DOMANDA, annulla=annulla).decode("utf-8", "replace")
    nomi = re.findall(r'href="([^"?/]*cntr_img2\.fits(?:\.gz)?)"', indice)
    if not nomi:
        raise ValueError(f"nessuna immagine «cntr_img2» per ObsID {obsid}")
    return base + nomi[0]


def _e_raggi_x(h):
    tel = str(h.get("TELESCOP", "")).upper()
    return "CHANDRA" in tel or "XMM" in tel or str(h.get("INSTRUME", "")).upper() in ("ACIS", "HRC")


def leggi_immagine(percorso):
    """Prima immagine 2D con coordinate celesti: dict(dati, wcs, raggi_x). Pan-STARRS: asinh → lineare."""
    from astropy.io import fits
    from astropy.wcs import WCS
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(percorso, memmap=True) as hdul:
            hp = hdul[0].header
            for hdu in hdul:
                h = hdu.header
                n = h.get("NAXIS", 0) if not h.get("ZIMAGE") else h.get("ZNAXIS", 0)
                try:
                    dati = hdu.data
                except Exception:
                    continue
                if dati is None or getattr(dati, "ndim", 0) not in (2, 3):
                    continue
                if dati.ndim == 3:
                    dati = dati[0]
                if dati.shape[0] < 8 or dati.shape[1] < 8:
                    continue
                w = WCS(h, naxis=2)
                if not w.has_celestial:
                    continue
                w = w.celestial
                d = np.array(dati, dtype=DTYPE)
                hd = {**{k: hp[k] for k in ("TELESCOP", "INSTRUME") if k in hp},
                      **{k: h[k] for k in ("TELESCOP", "INSTRUME", "BSOFTEN", "BOFFSET") if k in h}}
                break
            else:
                raise ValueError("nel file non c'è un'immagine con coordinate celesti")
    if "BSOFTEN" in hd and "BOFFSET" in hd:            # Pan-STARRS: scala asinh
        a = 2.5 / math.log(10)
        d = (float(hd["BOFFSET"]) + float(hd["BSOFTEN"]) * 2 * np.sinh(d.astype(np.float64) / a)).astype(DTYPE)
    x = _e_raggi_x(hd)
    if not x:
        d[d == 0] = np.nan                             # nei FITS ottici/IR lo 0 vuol dire «senza dati»
    return dict(dati=d, wcs=w, raggi_x=x)


def _sep_arcsec(ra1, dec1, ra2, dec2):
    return separazione_deg(ra1, dec1, ra2, dec2) * 3600


def scala_sorgente_arcsec(w, shape):
    ny, nx = shape
    x0, y0 = (nx - 1) / 2, (ny - 1) / 2
    ra, dec = w.all_pix2world(np.array([x0, x0 + 1, x0]), np.array([y0, y0, y0 + 1]), 0)
    return (_sep_arcsec(ra[0], dec[0], ra[1], dec[1]) + _sep_arcsec(ra[0], dec[0], ra[2], dec[2])) / 2


def riduci_blocchi(a, f, somma=False):
    """Media (o somma) a blocchi f×f, a strisce per non usare troppa memoria."""
    ny, nx = a.shape
    ny2, nx2 = ny // f * f, nx // f * f
    out = np.empty((ny2 // f, nx2 // f), DTYPE)
    passo = max(1, 4096 // f) * f
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for y0 in range(0, ny2, passo):
            b = a[y0:min(y0 + passo, ny2), :nx2].reshape(-1, f, nx2 // f, f)
            r = np.nansum(b, axis=(1, 3)) if somma else np.nanmean(b, axis=(1, 3))
            if somma:
                r[np.all(~np.isfinite(b), axis=(1, 3))] = np.nan
            out[y0 // f:y0 // f + r.shape[0]] = r
    return out


def campiona(a, xs, ys):
    ok = np.isfinite(a)
    pieno = np.where(ok, a, 0).astype(DTYPE)
    v = ndi.map_coordinates(pieno, [ys, xs], order=1, mode="constant", cval=0.0, prefilter=False)
    pesi = ndi.map_coordinates(ok.astype(DTYPE), [ys, xs], order=1, mode="constant", cval=0.0, prefilter=False)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(pesi > 0.6, v / np.where(pesi > 0, pesi, 1), np.nan).astype(DTYPE)


def riproietta(img, griglia):
    """Sulla griglia di SkyView. Restituisce l'immagine con la riga 0 in ALTO (come il resto di Arcobaleno)."""
    d, w = img["dati"], img["wcs"]
    s_src = scala_sorgente_arcsec(w, d.shape)
    f = int(griglia.scala / s_src) if griglia.scala / s_src >= 2 else 1
    sorgente = riduci_blocchi(d, f, somma=img["raggi_x"]) if f > 1 else d
    n = griglia.n
    out = np.empty((n, n), DTYPE)
    for y0 in range(0, n, 256):
        ys, xs = np.mgrid[y0:min(y0 + 256, n), 0:n].astype(float)
        ra, dec = griglia.pix2world(xs.ravel(), ys.ravel())
        px, py = w.all_world2pix(ra, dec, 0)
        px, py = np.asarray(px, float), np.asarray(py, float)
        if f > 1:
            px, py = (px - (f - 1) / 2) / f, (py - (f - 1) / 2) / f
        out[y0:y0 + ys.shape[0]] = campiona(sorgente, px, py).reshape(ys.shape)
    if img["raggi_x"]:
        out *= (griglia.scala / (s_src * f)) ** 2       # conteggi per pixel della griglia
    return out[::-1].copy(), s_src


def adatta(sorgente, riferimento, minimo=200):
    """Coefficienti (a, b) per portare 'sorgente' alla luminosità di 'riferimento' nella zona comune."""
    ok = np.isfinite(sorgente) & np.isfinite(riferimento)
    if ok.sum() < minimo:
        return None
    s, r = sorgente[ok].astype(np.float64), riferimento[ok].astype(np.float64)
    q = np.array([30, 50, 70, 85, 95, 99])
    ps, pr = np.percentile(s, q), np.percentile(r, q)
    A = np.vstack([ps, np.ones_like(ps)]).T
    try:
        (a, b), *_ = np.linalg.lstsq(A, pr, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if not np.isfinite(a) or a <= 0:
        ds = ps[-1] - ps[1]
        if ds <= 0:
            return None
        a = (pr[-1] - pr[1]) / ds
        b = pr[1] - a * ps[1]
    return float(a), float(b)


def _bordo(maschera):
    if ndi is None:
        return np.zeros_like(maschera)
    return maschera & ~ndi.binary_erosion(maschera, iterations=1)


def applica(ris, scelti, avviso=print, annulla=None, progresso=None, cartella_tmp=None):
    """
    Scarica i candidati scelti, li riproietta e li mette nelle bande. Restituisce
    l'elenco delle bande cambiate. I FITS scaricati vengono cancellati alla fine.
    'progresso(frazione, testo)'.
    """
    griglia = Griglia.da_risultato(ris)
    per_banda = {}
    for c in scelti:
        per_banda.setdefault(c["banda"], []).append(c)
    for v in per_banda.values():
        v.sort(key=lambda c: -c["punteggio"])
    tmp = cartella_tmp or tempfile.mkdtemp(prefix="arcobaleno_alta_")
    os.makedirs(tmp, exist_ok=True)
    cambiate = []
    totale = max(len(scelti), 1)
    fatti = [0]
    try:
        for chiave, lista in per_banda.items():
            banda = next(b for b in ris.bande if b.chiave == chiave)
            unita, usati, x_ray = None, [], False
            for c in lista:
                _controlla(annulla)
                nome = re.sub(r"[^\w.\-]+", "_", c["nome_file"] or f"{c['obsid']}.fits")
                dest = os.path.join(tmp, nome)
                try:
                    url = url_chandra(c["obsid"], annulla) if c["tipo"] == "chandra" else c["url"]
                    c["url"] = url
                    avviso(f"{banda.nome}: scarico {c['telescopio']} {c['filtro']} ({formatta_dimensione(c['dimensione'])})…")

                    def pr(n, tot, c=c):
                        if progresso:
                            f = n / tot if tot else 0.5
                            progresso((fatti[0] + 0.8 * min(f, 1)) / totale,
                                      f"{c['telescopio']} {c['filtro']}: {formatta_dimensione(n)}"
                                      + (f" di {formatta_dimensione(tot)}" if tot else ""))
                    scarica_file(url, dest, avviso, annulla, pr, c["dimensione"])
                    _controlla(annulla)
                    avviso(f"{banda.nome}: riproietto {c['telescopio']} {c['filtro']} sulla griglia di SkyView…")
                    img = leggi_immagine(dest)
                    a, s_src = riproietta(img, griglia)
                    del img
                    x_ray = x_ray or c["tipo"] == "chandra"
                    cop = float(np.isfinite(a).mean())
                    if cop < 0.005:
                        avviso(f"{banda.nome}: {c['telescopio']} {c['filtro']} non copre il campo: scartato")
                        continue
                    if unita is None:
                        unita = a
                    else:
                        k = adatta(a, unita)
                        if k is None:
                            avviso(f"{banda.nome}: {c['telescopio']} {c['filtro']} non si sovrappone abbastanza: unito senza adattare")
                            k = (1.0, 0.0)
                        nuovi = ~np.isfinite(unita) & np.isfinite(a)
                        unita[nuovi] = a[nuovi] * k[0] + k[1]
                    usati.append(dict(c, scala_sorgente=s_src, copertura_vera=cop))
                    avviso(f"{banda.nome}: {c['telescopio']} {c['filtro']} ✓ (pixel {s_src:.2f}″, copre il {cop * 100:.0f}% del campo)")
                except M.Annullato:
                    raise
                except Exception as e:
                    avviso(f"{banda.nome}: {c['telescopio']} {c['filtro']} non usato ({type(e).__name__}: {str(e)[:150]})")
                finally:
                    fatti[0] += 1
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
            if unita is None:
                continue
            impronta = np.isfinite(unita)
            liscia = max(3 * ris.pixel_arcsec, 2.0) if x_ray else 0.0
            # i pixel senza dati sono già NaN (leggi_immagine): gli zeri sono dati veri
            y_alta, scop_alta, info = M.prepara_banda(unita, liscia, ris.pixel_arcsec, zeri_validi=True)
            if y_alta is None:
                avviso(f"{banda.nome}: l'immagine ad alta risoluzione è vuota, resto con SkyView")
                continue
            if ndi is not None:              # i buchi interni (nucleo saturo) li ha già riempiti prepara_banda
                impronta = ndi.binary_fill_holes(impronta)
            img, scop = unisci_con_skyview(y_alta, impronta, banda, avviso)
            info = dict(info, copertura=float((~scop).mean()))
            if not hasattr(banda, "skyview"):
                banda.skyview = dict(img=banda.img, scoperto=banda.scoperto, info=banda.info,
                                     etichetta=banda.etichetta, lunghezza=banda.lunghezza,
                                     survey=banda.survey, url=banda.url)
            primo = usati[0]
            banda.img, banda.scoperto, banda.info = img, scop, info
            dettaglio = primo["filtro"] if primo["filtro"] != primo["lunghezza"] else primo["strumento"]
            banda.etichetta = f"{primo['telescopio']} {dettaglio}" + (f" + {len(usati) - 1}" if len(usati) > 1 else "")
            banda.lunghezza = primo["lunghezza"]
            banda.alta = usati
            banda.impronta = impronta if not impronta.all() else None
            banda.messaggio = (f"alta risoluzione, copre il {impronta.mean() * 100:.0f}% del campo"
                               + ("; resto da SkyView" if not impronta.all() and banda.skyview.get("img") is not None else ""))
            cambiate.append(banda)
    finally:
        if cartella_tmp is None:
            shutil.rmtree(tmp, ignore_errors=True)
    if progresso:
        progresso(1.0, "fatto")
    avviso(f"Alta risoluzione: {len(cambiate)} bande migliorate"
           + (": " + ", ".join(b.nome for b in cambiate) if cambiate else ""))
    return cambiate


COPERTURA_PIENA = 0.95       # sopra: l'alta risoluzione tiene i suoi toni
SFUMATURA = 0.025            # larghezza del bordo sfumato, in frazione del lato


def accorda_toni(y, rif, zona, n=101):
    """Curva dei toni (monotona) che porta 'y' ad avere, nella zona comune, la stessa
    distribuzione di 'rif': le due immagini si raccordano senza salti di luminosità."""
    q = np.linspace(0, 100, n)
    qa = np.percentile(y[zona], q)
    qr = np.percentile(rif[zona], q)
    qa = np.maximum.accumulate(qa + np.arange(n) * 1e-7)
    return np.interp(y, qa, qr).astype(np.float32)


def unisci_con_skyview(y_alta, impronta, banda, avviso=print):
    """
    Immagine finale 0–1 e maschera «senza dati». Se l'alta risoluzione copre quasi tutto
    il campo resta com'è; altrimenti i suoi toni vengono accordati a SkyView nella zona
    comune e il bordo sfuma per qualche pixel nell'immagine di SkyView.
    """
    y_sky = banda.img
    sky_ok = ~banda.scoperto if banda.scoperto is not None else np.ones_like(impronta)
    if y_sky is None or impronta.mean() >= COPERTURA_PIENA:
        return y_alta, ~impronta
    zona = impronta & sky_ok
    if zona.sum() > 200:
        y_alta = accorda_toni(y_alta, y_sky, zona)
    n = impronta.shape[0]
    if ndi is not None:
        dist = ndi.distance_transform_edt(impronta)
        w = np.clip(dist / max(SFUMATURA * n, 1.0), 0, 1).astype(np.float32)
    else:
        w = impronta.astype(np.float32)
    w = np.where(sky_ok, w, impronta.astype(np.float32))
    out = w * np.where(impronta, y_alta, 0) + (1 - w) * np.where(sky_ok, y_sky, 0)
    scop = ~impronta & ~sky_ok
    out[scop] = 0
    avviso(f"{banda.nome}: fuori dall'alta risoluzione uso SkyView ({banda.etichetta}), raccordato nei toni")
    return np.clip(out, 0, 1).astype(np.float32), scop


def torna_a_skyview(ris):
    """Rimette le bande di SkyView al posto di quelle ad alta risoluzione."""
    n = 0
    for b in ris.bande:
        s = getattr(b, "skyview", None)
        if not s:
            continue
        b.img, b.scoperto, b.info = s["img"], s["scoperto"], s["info"]
        b.etichetta, b.lunghezza, b.survey, b.url = s["etichetta"], s["lunghezza"], s["survey"], s["url"]
        b.alta, b.impronta = None, None
        b.messaggio = "SkyView"
        del b.skyview
        n += 1
    return n
