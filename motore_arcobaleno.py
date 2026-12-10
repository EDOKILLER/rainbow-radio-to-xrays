# -*- coding: utf-8 -*-
"""
Arcobaleno 2.1 – motore (senza Tk e senza astropy).

Scarica da SkyView (NASA/GSFC) lo stesso campo di cielo in sei bande, dal radio
ai raggi X, già allineate sulla stessa griglia; le prepara per la visione
(sottrazione del fondo, scala asinh, zone non coperte), crea le immagini PNG,
le composizioni a falsi colori, il video che attraversa lo spettro e il file
.sh per scaricare i FITS in un secondo momento (per AutoAstroPipe).

© 2026 Edoardo Battistel
"""
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
    from scipy import ndimage
except Exception:  # pragma: no cover - scipy c'è sia sul PC sia qui
    ndimage = None

VERSIONE = "2.1"
FIRMA = "© 2026 Edoardo Battistel"
AGENTE = f"Arcobaleno/{VERSIONE} (programma didattico Astropy)"
SKYVIEW = "https://skyview.gsfc.nasa.gov/cgi-bin/images"
TEMPO_MAX_RICHIESTA = 120      # secondi per ogni singola richiesta a SkyView
TEMPO_MAX_TOTALE = 10 * 60     # secondi per tutto lo scaricamento
RICHIESTE_INSIEME = 2          # richieste contemporanee a SkyView (con 3 rispondeva «Too Many Processes»)
ATTESA_OCCUPATO = 8.0          # prima attesa quando SkyView è sovraccarico (poi raddoppia fino a 60 s)

# ---------------------------------------------------------------------------
# Le sei bande (selezione fissa, dal radio ai raggi X).
# Per ogni banda: elenco di survey SkyView in ordine di preferenza; si usa la
# prima che copre davvero l'oggetto. 'liscia' = lisciatura gaussiana in
# secondi d'arco (per le immagini a conteggi di fotoni).
# ---------------------------------------------------------------------------
BANDE = [
    dict(chiave="radio", nome="Radio", breve="Radio", lunghezza="21 cm (1,4 GHz)",
         colore=(255, 70, 50),
         survey=[("VLA FIRST (1.4 GHz)", "VLA FIRST", 0.0, "21 cm (1,4 GHz)"),
                 ("NVSS", "VLA NVSS", 0.0, "21 cm (1,4 GHz)"),
                 ("GB6 (4850MHz)", "Green Bank GB6", 0.0, "6 cm (4,85 GHz)"),
                 ("WENSS", "Westerbork WENSS", 0.0, "92 cm (325 MHz)"),
                 ("TGSS ADR1", "GMRT TGSS", 0.0, "2 m (150 MHz)")]),
    dict(chiave="ir_medio", nome="Infrarosso medio", breve="IR medio", lunghezza="22 µm",
         colore=(255, 150, 40),
         survey=[("WISE 22", "WISE", 0.0, "22 µm")]),
    dict(chiave="ir_vicino", nome="Infrarosso vicino", breve="IR vicino", lunghezza="2,2 µm",
         colore=(245, 225, 50),
         survey=[("2MASS-K", "2MASS K", 0.0, "2,2 µm")]),
    dict(chiave="visibile", nome="Visibile", breve="Visibile", lunghezza="0,65 µm (rosso)",
         colore=(80, 225, 90),
         survey=[("DSS2 Red", "DSS2 rosso", 0.0, "0,65 µm (rosso)")]),
    dict(chiave="uv", nome="Ultravioletto", breve="UV", lunghezza="0,23 µm",
         colore=(60, 150, 255),
         survey=[("GALEX Near UV", "GALEX NUV", 3.0, "0,23 µm"),
                 ("GALEX Far UV", "GALEX FUV", 4.0, "0,15 µm"),
                 ("UVOT UVW1 Intensity", "Swift UVOT UVW1", 2.0, "0,26 µm"),
                 ("UVOT UVM2 Intensity", "Swift UVOT UVM2", 2.0, "0,22 µm")]),
    dict(chiave="x", nome="Raggi X", breve="Raggi X", lunghezza="0,1–2,4 keV",
         colore=(185, 90, 255),
         survey=[("PSPC 0.6 Deg-Int", "ROSAT PSPC", 12.0, "0,1–2,4 keV"),
                 ("PSPC 1.0 Deg-Int", "ROSAT PSPC", 12.0, "0,1–2,4 keV"),
                 ("SwiftXRTInt", "Swift XRT", 8.0, "0,2–10 keV"),
                 ("RASS-Cnt Broad", "ROSAT All-Sky Survey", 40.0, "0,1–2,4 keV")]),
]



class Annullato(Exception):
    pass


# ---------------------------------------------------------------------------
# Lettura FITS minima (SkyView restituisce un'unica immagine nell'HDU primaria)
# ---------------------------------------------------------------------------
def leggi_fits(dati: bytes):
    """Restituisce (immagine float64 con la riga 0 in ALTO, intestazione dict)."""
    if not dati.startswith(b"SIMPLE"):
        raise ValueError("la risposta non è un file FITS")
    h, pos, fine = {}, 0, False
    while not fine:
        blocco = dati[pos:pos + 2880]
        if len(blocco) < 2880:
            raise ValueError("intestazione FITS troncata")
        pos += 2880
        for i in range(36):
            r = blocco[i * 80:(i + 1) * 80].decode("ascii", "replace")
            chiave = r[:8].strip()
            if chiave == "END":
                fine = True
                break
            if r[8:10] == "= ":
                v = r[10:].strip()
                if v.startswith("'"):
                    v = v[1:].split("'")[0].strip()
                else:
                    v = v.split("/")[0].strip()
                    try:
                        v = float(v) if any(c in v for c in ".EeDd") else int(v)
                    except ValueError:
                        pass
                h.setdefault(chiave, v)
    bitpix = int(h["BITPIX"])
    n1, n2 = int(h.get("NAXIS1", 0)), int(h.get("NAXIS2", 0))
    if int(h.get("NAXIS", 0)) < 2 or n1 == 0 or n2 == 0:
        raise ValueError("il FITS non contiene un'immagine")
    tipo = {8: ">u1", 16: ">i2", 32: ">i4", 64: ">i8", -32: ">f4", -64: ">f8"}[bitpix]
    n = n1 * n2 * abs(bitpix) // 8
    if len(dati) < pos + n:
        raise ValueError("dati FITS troncati")
    a = np.frombuffer(dati[pos:pos + n], dtype=tipo).reshape(n2, n1).astype(np.float64)
    if bitpix > 0 and "BLANK" in h:
        a[a == float(h["BLANK"])] = np.nan
    a = a * float(h.get("BSCALE", 1.0)) + float(h.get("BZERO", 0.0))
    return a[::-1].copy(), h


# ---------------------------------------------------------------------------
# Scaricamento da SkyView
# ---------------------------------------------------------------------------
def url_skyview(survey, posizione, campo_gradi, pixel):
    q = {
        "Survey": survey,
        "Position": posizione,
        "Size": f"{campo_gradi:.6f}",
        "Pixels": str(int(pixel)),
        "Coordinates": "J2000",
        "Projection": "Tan",
        "Sampler": "LI",
        "Return": "FITS",
    }
    return SKYVIEW + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def _scarica(url, tempo_max=TEMPO_MAX_RICHIESTA):
    req = urllib.request.Request(url, headers={"User-Agent": AGENTE})
    with urllib.request.urlopen(req, timeout=tempo_max) as r:
        return r.read()


def nome_cartella(oggetto):
    s = re.sub(r"[^\w\-+.]+", "_", oggetto.strip(), flags=re.UNICODE).strip("_")
    return s or "oggetto"


# ---------------------------------------------------------------------------
# Preparazione di una banda per la visione
# ---------------------------------------------------------------------------
def _liscia(a, valido, sigma_px):
    """Lisciatura gaussiana normalizzata (ignora i pixel non coperti)."""
    if ndimage is None or sigma_px < 0.5:
        return a
    w = valido.astype(np.float64)
    num = ndimage.gaussian_filter(np.where(valido, a, 0.0), sigma_px)
    den = ndimage.gaussian_filter(w, sigma_px)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    return np.where(valido, out, a)


def zone_non_coperte(a, zeri_validi=False):
    """Pixel senza dati: NaN oppure grandi zone di zeri esatti (bordi delle survey).
    Con zeri_validi (raggi X: lo zero vuol dire «nessun fotone») contano solo i NaN."""
    nan = ~np.isfinite(a)
    if zeri_validi:
        return nan
    zeri = np.isfinite(a) & (a == 0)
    if ndimage is not None and zeri.any():
        grandi = ndimage.binary_opening(zeri, structure=np.ones((9, 9), bool))
    else:
        grandi = zeri if zeri.mean() > 0.98 else np.zeros_like(zeri)
    return nan | grandi


def buchi_interni(scoperto, frazione_max=0.01):
    """Piccole zone senza dati chiuse dentro l'immagine (es. nucleo saturo di WISE)."""
    if ndimage is None or not scoperto.any():
        return np.zeros_like(scoperto)
    etich, n = ndimage.label(scoperto)
    if n == 0:
        return np.zeros_like(scoperto)
    bordo = np.unique(np.concatenate([etich[0], etich[-1], etich[:, 0], etich[:, -1]]))
    dim = np.bincount(etich.ravel())
    lim = frazione_max * scoperto.size
    buone = np.zeros(n + 1, bool)
    buone[1:] = dim[1:] <= lim
    buone[bordo] = False
    return buone[etich]


def riempi_buchi(a, buchi, scoperto):
    """Riempie ogni buco col valore più alto dei pixel buoni intorno (un nucleo saturo è il punto più luminoso)."""
    a = a.copy()
    etich, n = ndimage.label(buchi)
    for k, sl in enumerate(ndimage.find_objects(etich), 1):
        if sl is None:
            continue
        y0, y1 = max(sl[0].start - 4, 0), min(sl[0].stop + 4, a.shape[0])
        x0, x1 = max(sl[1].start - 4, 0), min(sl[1].stop + 4, a.shape[1])
        comp = etich[y0:y1, x0:x1] == k
        anello = ndimage.binary_dilation(comp, iterations=3) & ~comp & ~scoperto[y0:y1, x0:x1]
        v = a[y0:y1, x0:x1][anello]
        v = v[np.isfinite(v)]
        if v.size:
            blocco = a[y0:y1, x0:x1]
            blocco[comp] = float(v.max())
    return a


def prepara_banda(a, liscia_arcsec=0.0, pixel_arcsec=1.0, zeri_validi=False):
    """Da immagine grezza a valori 0–1 (scala asinh). Restituisce (img, scoperto, info)."""
    scoperto = zone_non_coperte(a, zeri_validi)
    buchi = buchi_interni(scoperto)
    n_buchi = int(buchi.sum())
    if n_buchi:
        a = riempi_buchi(a, buchi, scoperto)
        scoperto = scoperto & ~buchi
    valido = ~scoperto
    copertura = float(valido.mean())
    h, w = a.shape
    c = valido[h // 2 - h // 10:h // 2 + h // 10 + 1, w // 2 - w // 10:w // 2 + w // 10 + 1]
    copertura_centro = float(c.mean()) if c.size else 0.0
    info = dict(copertura=copertura, copertura_centro=copertura_centro, buchi_riempiti=n_buchi)
    if valido.sum() < 100:
        return None, scoperto, info
    a = np.where(valido, a, np.nan)
    if liscia_arcsec > 0:
        a = _liscia(np.nan_to_num(a), valido, liscia_arcsec / max(pixel_arcsec, 1e-6) / 2.355)
        a = np.where(valido, a, np.nan)
    v = a[valido]
    fondo = float(np.median(v))
    rumore = float(np.median(np.abs(v - fondo))) * 1.4826
    alto = float(np.percentile(v, 99.8))
    if not np.isfinite(alto) or alto <= fondo:
        alto = fondo + max(rumore * 20, 1e-12)
    if float(np.std(v)) == 0:
        return None, scoperto, info
    # il punto più scuro mostrato sta poco sotto il fondo: il cielo resta nero ma non "bruciato"
    basso = fondo + 0.5 * rumore
    x = (a - basso) / (alto - basso)
    x = np.clip(np.nan_to_num(x, nan=0.0), 0, None)
    morbido = 10.0
    y = np.arcsinh(morbido * x) / np.arcsinh(morbido)
    y = np.clip(y, 0, 1).astype(np.float32)
    y[scoperto] = 0
    info.update(fondo=fondo, rumore=rumore, alto=alto)
    return y, scoperto, info


# ---------------------------------------------------------------------------
# Risultati
# ---------------------------------------------------------------------------
class Banda:
    def __init__(self, definizione):
        self.d = definizione
        self.chiave = definizione["chiave"]
        self.nome = definizione["nome"]
        self.breve = definizione["breve"]
        self.lunghezza = definizione["lunghezza"]
        self.colore = definizione["colore"]
        self.survey = None          # nome SkyView usato
        self.etichetta = None       # nome leggibile del telescopio
        self.url = None
        self.alternative = []       # (survey, url) provate o di riserva
        self.img = None             # float32 0–1, riga 0 in alto
        self.scoperto = None        # bool, True = nessun dato
        self.info = {}
        self.messaggio = ""
        self.occupato = False
        self.grezza = None          # immagine SkyView non elaborata (riga 0 in alto, NaN = senza dati)
        self.alta = None            # elenco dei file d'archivio usati («Alta risoluzione»)
        self.impronta = None        # pixel coperti dall'alta risoluzione (None = tutto il campo)

    @property
    def presente(self):
        return self.img is not None

    def titolo(self):
        if not self.presente:
            return f"{self.nome} – non disponibile"
        return f"{self.nome} · {self.etichetta} · {self.lunghezza}" + (" · alta risoluzione" if self.alta else "")


class Risultato:
    def __init__(self, oggetto, campo_arcmin, pixel):
        self.oggetto = oggetto
        self.campo_arcmin = float(campo_arcmin)
        self.pixel = int(pixel)
        self.bande = [Banda(b) for b in BANDE]
        self.ra = None
        self.dec = None
        self.risolto = ""
        self.data = dt.datetime.now()

    @property
    def presenti(self):
        return [b for b in self.bande if b.presente]

    @property
    def pixel_arcsec(self):
        return self.campo_arcmin * 60.0 / self.pixel


def _dormi(secondi, annulla):
    fine = time.time() + secondi
    while time.time() < fine:
        if annulla is not None and annulla.is_set():
            raise Annullato()
        time.sleep(min(0.25, max(fine - time.time(), 0)))


def _occupato(dati):
    """SkyView sovraccarico: «Too Many Processes … our system is overloaded …»."""
    if dati is None or dati.startswith(b"SIMPLE"):
        return False
    t = dati[:2000].lower()
    return b"too many processes" in t or b"overloaded" in t or b"too many simultaneous" in t


class Sportello:
    """
    Regola le richieste a SkyView: al massimo RICHIESTE_INSIEME alla volta e, quando
    SkyView dice di essere sovraccarico, tutte le bande aspettano insieme (8, 16, 32,
    60 s…) prima di riprovare LA STESSA survey.
    """

    def __init__(self, insieme=RICHIESTE_INSIEME):
        self.sem = threading.Semaphore(insieme)
        self.lock = threading.Lock()
        self.pausa_fino = 0.0
        self.attesa = 0.0
        self.stato_occupato = False   # SkyView è stato sovraccarico almeno una volta in questa ricerca

    def aspetta(self, annulla, scadenza):
        while True:
            with self.lock:
                t = self.pausa_fino - time.time()
            if t <= 0:
                return True
            if time.time() + t > scadenza:
                return False
            _dormi(min(t, 1.0), annulla)

    def occupato(self):
        with self.lock:
            self.stato_occupato = True
            self.attesa = min(max(self.attesa * 2, ATTESA_OCCUPATO), 60.0)
            self.pausa_fino = max(self.pausa_fino, time.time() + self.attesa)
            return self.attesa

    def libero(self):
        with self.lock:
            self.attesa = self.attesa / 2 if self.attesa > ATTESA_OCCUPATO else 0.0


def _chiedi(url, banda, sportello, avviso, annulla, scadenza):
    """Scarica un URL di SkyView rispettando lo sportello. Restituisce (dati, errore)."""
    errore = None
    tentativi_rete = 0
    while True:
        if annulla is not None and annulla.is_set():
            raise Annullato()
        if not sportello.aspetta(annulla, scadenza):
            banda.occupato = True
            return None, "tempo massimo raggiunto aspettando SkyView"
        resto = scadenza - time.time()
        if resto < 5:
            if sportello.stato_occupato:
                banda.occupato = True
            return None, "tempo massimo raggiunto"
        try:
            with sportello.sem:
                dati = _scarica(url, min(TEMPO_MAX_RICHIESTA, resto))
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504):
                dati = b"too many processes"
            else:
                return None, e
        except Annullato:
            raise
        except Exception as e:  # rete, tempo scaduto
            errore = e
            tentativi_rete += 1
            if tentativi_rete < 2 and time.time() + 10 < scadenza:
                _dormi(3, annulla)
                continue
            return None, errore
        if _occupato(dati):
            banda.occupato = True
            w = sportello.occupato()
            avviso(f"{banda.nome}: SkyView è sovraccarico, aspetto {w:.0f} s e riprovo la stessa survey")
            continue
        sportello.libero()
        banda.occupato = False
        return dati, None


def _prova_banda(banda, oggetto, campo_gradi, pixel, pixel_arcsec, avviso, annulla, scadenza, sportello=None):
    sportello = sportello or Sportello()
    migliore = None
    for survey, etichetta, liscia, lunghezza in banda.d["survey"]:
        if annulla is not None and annulla.is_set():
            raise Annullato()
        url = url_skyview(survey, oggetto, campo_gradi, pixel)
        banda.alternative.append((survey, url))
        resto = scadenza - time.time()
        if resto < 5:
            banda.messaggio = "tempo massimo raggiunto"
            if sportello.stato_occupato:
                banda.occupato = True
            break
        avviso(f"{banda.nome}: chiedo {etichetta} a SkyView («{survey}»)…")
        dati, errore = _chiedi(url, banda, sportello, avviso, annulla, scadenza)
        if dati is None:
            if isinstance(errore, str):
                banda.messaggio = errore
                avviso(f"{banda.nome}: {errore}")
                break
            avviso(f"{banda.nome}: {etichetta} non risponde ({type(errore).__name__}: {errore})")
            continue
        try:
            a, h = leggi_fits(dati)
        except Exception as e:
            testo = dati[:300].decode("utf-8", "replace")
            testo = re.sub(r"<[^>]+>", " ", testo)
            testo = " ".join(testo.split())[:150]
            avviso(f"{banda.nome}: {etichetta} non ha restituito un FITS ({e}; «{testo}»)")
            continue
        img, scoperto, info = prepara_banda(a, liscia, pixel_arcsec, zeri_validi=banda.chiave == "x")
        grezza = a.astype(np.float32)
        grezza[scoperto] = np.nan
        candidato = (info.get("copertura_centro", 0), info.get("copertura", 0), survey, etichetta, url, img,
                     scoperto, info, h, lunghezza, grezza)
        if img is not None and info["copertura_centro"] >= 0.5:
            migliore = candidato
            break
        avviso(f"{banda.nome}: {etichetta} copre solo il {info['copertura'] * 100:.0f}% del campo")
        if img is not None and (migliore is None or candidato[:2] > migliore[:2]):
            migliore = candidato
    if migliore is None:
        if getattr(banda, "occupato", False):
            banda.messaggio = "SkyView sovraccarico: riprova più tardi («Riprova le mancanti»)"
        elif not banda.messaggio:
            banda.messaggio = "nessuna survey copre questo oggetto"
        avviso(f"{banda.nome}: {banda.messaggio}")
        return None
    _, _, survey, etichetta, url, img, scoperto, info, h, lunghezza, grezza = migliore
    banda.survey, banda.etichetta, banda.url = survey, etichetta, url
    banda.lunghezza = lunghezza
    banda.grezza = grezza            # valori originali di SkyView (per completare l'alta risoluzione)
    banda.img, banda.scoperto, banda.info = img, scoperto, info
    banda.messaggio = f"ok, copertura {info['copertura'] * 100:.0f}%"
    avviso(f"{banda.nome}: {etichetta} ✓ (copertura {info['copertura'] * 100:.0f}%)")
    return h


# ---------------------------------------------------------------------------
# Dal nome alle coordinate (prima di chiedere le immagini)
# ---------------------------------------------------------------------------
NED_LOOKUP = "https://ned.ipac.caltech.edu/srs/ObjectLookup"
TEMPO_MAX_NOME = 25

# nomi italiani (o di uso comune) → nome che i cataloghi conoscono
ALIAS = {
    "cassiopea a": "Cassiopeia A", "cas a": "Cassiopeia A",
    "cigno a": "Cygnus A", "cyg a": "Cygnus A",
    "centauro a": "Centaurus A", "cen a": "Centaurus A",
    "vergine a": "Virgo A", "toro a": "Taurus A", "perseo a": "Perseus A",
    "ercole a": "Hercules A", "idra a": "Hydra A", "fornace a": "Fornax A",
    "sagittario a": "Sagittarius A", "sagittario a*": "Sgr A*",
    "nebulosa del granchio": "M 1", "granchio": "M 1", "crab": "M 1",
    "galassia di andromeda": "M 31", "andromeda": "M 31",
    "galassia del triangolo": "M 33", "triangolo": "M 33",
    "nebulosa di orione": "M 42", "orione": "M 42",
    "galassia vortice": "M 51", "vortice": "M 51",
    "galassia sigaro": "M 82", "sigaro": "M 82",
    "galassia di bode": "M 81", "bode": "M 81",
    "galassia sombrero": "M 104", "sombrero": "M 104",
    "galassia girandola": "M 101", "girandola": "M 101",
    "nebulosa anello": "M 57", "anello": "M 57", "nebulosa ad anello": "M 57",
    "nebulosa manubrio": "M 27", "manubrio": "M 27",
    "nebulosa laguna": "M 8", "laguna": "M 8", "nebulosa aquila": "M 16", "aquila": "M 16",
    "nebulosa omega": "M 17", "nebulosa trifida": "M 20", "trifida": "M 20",
    "pleiadi": "M 45", "presepe": "M 44", "ammasso di ercole": "M 13",
    "nebulosa testa di cavallo": "Barnard 33", "testa di cavallo": "Barnard 33",
    "nebulosa elica": "NGC 7293", "elica": "NGC 7293",
    "nebulosa velo": "NGC 6960", "velo": "NGC 6960",
    "nebulosa rosetta": "NGC 2237", "rosetta": "NGC 2237",
    "nebulosa bolla": "NGC 7635", "bolla": "NGC 7635",
    "nebulosa nord america": "NGC 7000", "nord america": "NGC 7000",
    "quintetto di stephan": "Stephan's Quintet", "antenne": "NGC 4038",
    "eta carinae": "Eta Carinae", "eta carene": "Eta Carinae",
    "supernova di tycho": "Tycho SNR", "tycho": "Tycho SNR",
    "supernova di keplero": "Kepler SNR", "keplero": "Kepler SNR",
    "sn 1987a": "SN 1987A", "3c 273": "3C 273", "3c273": "3C 273",
}


class NomeNonTrovato(Exception):
    pass


def _normalizza(s):
    return " ".join(s.strip().lower().replace("’", "'").split())


def sembra_coordinate(s):
    """«299.87, 40.73», «19 59 28.3 +40 44 02», «19h59m28s +40d44m02s»…"""
    t = s.strip()
    return re.fullmatch(r"[+\-]?\d[\d\s.,:;+\-hmsd°'\"″′]*", t) is not None


def _ned(nome):
    dati = urllib.parse.urlencode({"json": json.dumps({"name": {"v": nome}})}).encode()
    req = urllib.request.Request(NED_LOOKUP, data=dati, headers={"User-Agent": AGENTE,
                                                                 "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TEMPO_MAX_NOME) as r:
        j = json.loads(r.read().decode("utf-8", "replace"))
    if int(j.get("ResultCode", 0)) != 3:
        return None
    p = j["Preferred"]
    return float(p["Position"]["RA"]), float(p["Position"]["Dec"]), str(p.get("Name", nome)).strip()


def risolvi_nome(oggetto, avviso=print):
    """
    Restituisce (posizione per SkyView, ra, dec, descrizione).
    Ordine: coordinate scritte dall'utente → nome tradotto/originale su NED →
    nome tradotto/originale direttamente su SkyView (piccola immagine di prova).
    """
    if sembra_coordinate(oggetto):
        return oggetto, None, None, "coordinate scritte a mano"
    candidati = []
    al = ALIAS.get(_normalizza(oggetto))
    if al:
        candidati.append(al)
    candidati.append(oggetto.strip())
    if al:
        avviso(f"«{oggetto}» → «{al}» (nome usato dai cataloghi)")
    for c in candidati:
        try:
            r = _ned(c)
        except Exception as e:
            avviso(f"NED non risponde per «{c}» ({type(e).__name__}): provo con SkyView")
            r = None
            break
        if r:
            ra, dec, nome = r
            avviso(f"NED: «{c}» = {nome}, AR {ra:.5f}°, Dec {dec:+.5f}°")
            return f"{ra:.6f},{dec:.6f}", ra, dec, f"{nome} (NED)"
    for c in candidati:
        try:
            a, h = leggi_fits(_scarica(url_skyview("DSS2 Red", c, 0.05, 16), 60))
            ra, dec = float(h["CRVAL1"]), float(h["CRVAL2"])
            avviso(f"SkyView: «{c}» = AR {ra:.5f}°, Dec {dec:+.5f}°")
            return f"{ra:.6f},{dec:.6f}", ra, dec, f"{c} (SkyView)"
        except Exception:
            continue
    raise NomeNonTrovato(
        f"Non trovo «{oggetto}» né su NED né su SkyView. Prova il nome inglese o di catalogo "
        "(es. Cassiopeia A, M 1, NGC 7635, 3C 273) oppure le coordinate «AR, Dec» in gradi "
        "(es. 350.85, 58.81).")


def scarica_tutto(oggetto, campo_arcmin=15.0, pixel=800, avviso=print, annulla=None):
    """Trova le coordinate, poi scarica le sei bande (3 alla volta). Restituisce un Risultato."""
    ris = Risultato(oggetto, campo_arcmin, pixel)
    campo_gradi = campo_arcmin / 60.0
    posizione, ris.ra, ris.dec, ris.risolto = risolvi_nome(oggetto, avviso)
    ris.posizione = posizione
    avviso(f"Scarico «{oggetto}» da SkyView: campo {campo_arcmin:g}′, {pixel} × {pixel} pixel")
    return _scarica_bande(ris, ris.bande, avviso, annulla)


def scarica_mancanti(ris, avviso=print, annulla=None):
    """Riprova solo le bande che mancano (es. dopo «SkyView sovraccarico»)."""
    mancanti = [b for b in ris.bande if not b.presente]
    if not mancanti:
        avviso("Nessuna banda da riprovare.")
        return ris
    for b in mancanti:
        b.alternative, b.messaggio, b.occupato = [], "", False
    avviso("Riprovo: " + ", ".join(b.nome for b in mancanti))
    return _scarica_bande(ris, mancanti, avviso, annulla)


def _scarica_bande(ris, bande, avviso, annulla):
    posizione = getattr(ris, "posizione", None) or ris.oggetto
    campo_gradi = ris.campo_arcmin / 60.0
    pixel = ris.pixel
    scadenza = time.time() + TEMPO_MAX_TOTALE
    sportello = Sportello()
    with cf.ThreadPoolExecutor(max_workers=RICHIESTE_INSIEME) as ex:
        futuri = {ex.submit(_prova_banda, b, posizione, campo_gradi, pixel, ris.pixel_arcsec,
                            avviso, annulla, scadenza, sportello): b for b in bande}
        for f in cf.as_completed(futuri):
            try:
                h = f.result()
            except Annullato:
                raise
            except Exception as e:
                b = futuri[f]
                b.messaggio = f"errore: {e}"
                avviso(f"{b.nome}: errore {e}")
                continue
            if h is not None and ris.ra is None:
                try:
                    ris.ra, ris.dec = float(h["CRVAL1"]), float(h["CRVAL2"])
                except Exception:
                    pass
    if annulla is not None and annulla.is_set():
        raise Annullato()
    if ris.ra is not None:
        avviso(f"Centro: AR {ris.ra:.5f}°, Dec {ris.dec:+.5f}°")
    avviso(f"Bande disponibili: {len(ris.presenti)} su {len(ris.bande)}")
    if any(b.occupato and not b.presente for b in ris.bande):
        avviso("SkyView era sovraccarico: premi «Riprova le mancanti» fra qualche minuto.")
    return ris


# ---------------------------------------------------------------------------
# Colori e composizioni
# ---------------------------------------------------------------------------
def _tratteggio(h, w):
    yy, xx = np.mgrid[0:h, 0:w]
    righe = ((xx + yy) // 7) % 3 == 0
    t = np.empty((h, w, 3), np.float32)
    t[:] = (0.16, 0.16, 0.18)
    t[righe] = (0.25, 0.25, 0.28)
    return t


def colora(banda, grigio=False):
    """Immagine RGB float 0–1: nero → colore della banda → bianco."""
    y = banda.img
    c = np.array((255, 255, 255) if grigio else banda.colore, np.float32) / 255.0
    base = np.clip(y * 1.35, 0, 1)[..., None] * c
    bianco = np.clip((y - 0.62) / 0.38, 0, 1)[..., None]
    rgb = base + (1 - base) * bianco
    if banda.scoperto is not None and banda.scoperto.any():
        t = _tratteggio(*y.shape)
        rgb = np.where(banda.scoperto[..., None], t, rgb)
    imp = getattr(banda, "impronta", None)
    if imp is not None and ndimage is not None and imp.any():
        bordo = imp & ~ndimage.binary_erosion(imp, iterations=1)
        bordo = ndimage.binary_dilation(bordo, iterations=max(1, imp.shape[0] // 500))
        hh, ww = imp.shape
        yy, xx = np.mgrid[0:hh, 0:ww]
        tratto = ((xx + yy) // max(4, hh // 100)) % 2 == 0
        rgb[bordo & tratto] = (0.85, 0.85, 0.85)
    return rgb.astype(np.float32)


SOGLIA_AREA = 0.25   # livello a cui si misura «quanto è estesa» una banda
PAVIMENTO = 0.05     # sotto questo valore è fondo cielo: non va schiarito


def bilancia(ris):
    """
    Per le composizioni: rende comparabili le bande.
    Una banda compatta (radio, WISE, X) ha pochi pixel luminosi e sparisce accanto al
    visibile, pieno di stelle e di disco. Si misura per ogni banda la frazione di pixel
    sopra SOGLIA_AREA; le bande più compatte vengono schiarite (gamma tra 0,4 e 1) verso
    il 60 % della banda più estesa, solo sopra il fondo cielo. Nessuna banda viene scurita. Restituisce {chiave: immagine 0–1}.
    """
    pres = ris.presenti
    if not pres:
        return {}
    frazioni = {b.chiave: float((b.img > SOGLIA_AREA).mean()) for b in pres}
    # si schiariscono solo le bande compatte, verso il 60 % della banda più estesa
    obiettivo = max(0.6 * max(frazioni.values()), 0.01)
    out = {}
    gamma = {}
    for b in pres:
        y = np.clip((b.img - PAVIMENTO) / (1 - PAVIMENTO), 0, 1)
        q = float(np.percentile(y, 100 * (1 - obiettivo)))
        if 0.002 < q < 0.999:
            g = math.log(SOGLIA_AREA) / math.log(q)
        else:
            g = 1.0
        g = min(max(g, 0.40), 1.0)
        gamma[b.chiave] = round(g, 2)
        out[b.chiave] = np.power(y, g, dtype=np.float32)
    ris.gamma_composizioni = gamma
    return out


def composizione_arcobaleno(ris):
    """Tutte le bande insieme, ciascuna col suo colore (fusione «screen»), dopo il bilanciamento."""
    pres = ris.presenti
    if not pres:
        return None
    bil = bilancia(ris)
    h, w = pres[0].img.shape
    resto = np.ones((h, w, 3), np.float32)
    for b in pres:
        c = np.array(b.colore, np.float32) / 255.0
        resto *= 1 - np.clip(bil[b.chiave] * 0.85, 0, 1)[..., None] * c
    return np.clip(1 - resto, 0, 1)


def _primo(ris, chiavi):
    for k in chiavi:
        for b in ris.bande:
            if b.chiave == k and b.presente:
                return b
    return None


def composizione_tre_mondi(ris):
    """Infrarosso in rosso, visibile in verde-giallo, raggi X in blu (stile NASA per M 82)."""
    r = _primo(ris, ["ir_medio", "ir_vicino", "radio"])
    g = _primo(ris, ["visibile", "ir_vicino"])
    bl = _primo(ris, ["x", "uv"])
    usate = [x for x in (r, g, bl) if x is not None]
    if len(usate) < 2:
        return None, []
    bil = bilancia(ris)
    h, w = usate[0].img.shape
    z = np.zeros((h, w), np.float32)
    R = bil[r.chiave] if r else z
    G = bil[g.chiave] if g else z
    B = bil[bl.chiave] if bl else z
    # il visibile è il più «pieno» (disco e stelle): un po' attenuato, poca luce nei canali vicini
    scr = lambda a, b: 1 - (1 - a) * (1 - b)
    rgb = np.stack([scr(R, 0.15 * G), 0.80 * G, scr(B, 0.12 * G)], axis=-1)
    minuscola = lambda t: t[:1].lower() + t[1:]
    parti = [f"{minuscola(x.nome)} in {c}" for x, c in ((r, "rosso"), (g, "verde"), (bl, "blu")) if x]
    return np.clip(rgb, 0, 1).astype(np.float32), parti


# ---------------------------------------------------------------------------
# Disegno dei quadri (immagine + barra dello spettro + firma)
# ---------------------------------------------------------------------------
_FONT_CACHE = {}
_FONT_PERCORSI = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
]


def font(dim, grassetto=False):
    dim = max(8, int(dim))
    k = (dim, grassetto)
    if k in _FONT_CACHE:
        return _FONT_CACHE[k]
    scelte = [p for p in _FONT_PERCORSI if ("Bold" in p or p.endswith("b.ttf")) == grassetto]
    f = None
    for p in scelte + _FONT_PERCORSI:
        if os.path.exists(p):
            try:
                f = ImageFont.truetype(p, dim)
                break
            except Exception:
                pass
    if f is None:
        try:
            f = ImageFont.load_default(size=dim)
        except TypeError:
            f = ImageFont.load_default()
    _FONT_CACHE[k] = f
    return f


def _barra_scala(campo_arcmin):
    """Lunghezza «tonda» della barra di scala, in primi, ~1/5 del campo."""
    obiettivo = campo_arcmin / 5
    for v in (0.25, 0.5, 1, 2, 3, 5, 10, 15, 20, 30, 60, 120):
        if v >= obiettivo * 0.7:
            return v
    return 120


def a_immagine(rgb, lato):
    im = Image.fromarray((np.clip(rgb, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
    if im.size != (lato, lato):
        im = im.resize((lato, lato), Image.LANCZOS)
    return im


def disegna_quadro(base, ris, titolo, posizione=None, lato=None, sottotitolo=None):
    """
    base: PIL RGB quadrata (già alla dimensione 'lato') o array float.
    posizione: punto sullo spettro (0 = radio … 5 = raggi X) o None per le composizioni.
    Restituisce un'immagine PIL lato × (lato + barra).
    """
    if not isinstance(base, Image.Image):
        base = a_immagine(base, lato or ris.pixel)
    lato = base.size[0]
    barra = int(round(lato * 0.17)) // 2 * 2
    out = Image.new("RGB", (lato, lato + barra), (12, 12, 18))
    out.paste(base, (0, 0))
    d = ImageDraw.Draw(out, "RGBA")
    m = lato / 1000.0

    # nome dell'oggetto e campo, in alto a sinistra
    f1 = font(34 * m, True)
    f2 = font(22 * m)
    d.text((22 * m, 16 * m), ris.oggetto, font=f1, fill=(255, 255, 255, 235),
           stroke_width=max(1, int(3 * m)), stroke_fill=(0, 0, 0, 200))
    if sottotitolo:
        d.text((22 * m, 58 * m), sottotitolo, font=f2, fill=(230, 230, 230, 220),
               stroke_width=max(1, int(2 * m)), stroke_fill=(0, 0, 0, 200))

    # bussola N/E in alto a destra
    cx, cy, L = lato - 70 * m, 80 * m, 48 * m
    bianco = (255, 255, 255, 220)
    d.line([(cx, cy), (cx, cy - L)], fill=bianco, width=max(1, int(3 * m)))
    d.line([(cx, cy), (cx - L, cy)], fill=bianco, width=max(1, int(3 * m)))
    d.text((cx - 8 * m, cy - L - 30 * m), "N", font=f2, fill=bianco)
    d.text((cx - L - 28 * m, cy - 13 * m), "E", font=f2, fill=bianco)

    # barra di scala in basso a sinistra
    v = _barra_scala(ris.campo_arcmin)
    px = v / ris.campo_arcmin * lato
    x0, y0 = 26 * m, lato - 34 * m
    d.line([(x0, y0), (x0 + px, y0)], fill=bianco, width=max(2, int(5 * m)))
    et = f"{v:g}′" if v >= 1 else f"{v * 60:g}″"
    d.text((x0, y0 - 34 * m), et, font=f2, fill=bianco, stroke_width=max(1, int(2 * m)),
           stroke_fill=(0, 0, 0, 200))

    # filigrana sull'immagine
    fw = font(24 * m)
    tw = d.textlength(FIRMA, font=fw)
    d.text((lato - tw - 20 * m, lato - 44 * m), FIRMA, font=fw, fill=(255, 255, 255, 110))

    # ---- barra inferiore: titolo + spettro + firma
    y = lato
    dim = 30 * m
    ft = font(dim, True)
    while dim > 12 * m and d.textlength(titolo, font=ft) > lato - 44 * m:
        dim *= 0.94
        ft = font(dim, True)
    d.text((22 * m, y + 12 * m + (30 * m - dim) / 2), titolo, font=ft, fill=(255, 255, 255))
    fs = font(19 * m)
    n = len(ris.bande)
    sx0, sx1 = 22 * m, lato - 22 * m
    sy0, sy1 = y + 62 * m, y + 92 * m
    passo = (sx1 - sx0) / n
    for i, b in enumerate(ris.bande):
        a = sx0 + i * passo
        col = tuple(b.colore) + ((255,) if b.presente else (60,))
        d.rectangle([a + 2 * m, sy0, a + passo - 2 * m, sy1], fill=col)
        tc = (0, 0, 0) if b.presente else (150, 150, 150)
        tl = d.textlength(b.breve, font=fs)
        d.text((a + (passo - tl) / 2, sy0 + (sy1 - sy0 - 22 * m) / 2), b.breve, font=fs, fill=tc)
    if posizione is not None:
        xm = sx0 + (posizione + 0.5) * passo
        d.polygon([(xm, sy1 + 2 * m), (xm - 13 * m, sy1 + 22 * m), (xm + 13 * m, sy1 + 22 * m)],
                  fill=(255, 255, 255))
    fd = font(20 * m)
    d.text((22 * m, y + barra - 34 * m), "← onde lunghe · bassa energia", font=fd, fill=(170, 170, 185))
    t2 = "onde corte · alta energia →"
    d.text((lato / 2 - d.textlength(t2, font=fd) / 2 + 60 * m, y + barra - 34 * m), t2, font=fd,
           fill=(170, 170, 185))
    tf = d.textlength(FIRMA, font=fd)
    d.text((lato - tf - 22 * m, y + barra - 34 * m), FIRMA, font=fd, fill=(220, 200, 140))
    return out


# ---------------------------------------------------------------------------
# Sequenza per il cursore e per il video
# ---------------------------------------------------------------------------
class Sfogliatore:
    """Prepara una volta le immagini colorate e restituisce il quadro per una posizione."""

    def __init__(self, ris, lato, grigio=False):
        self.ris = ris
        self.lato = lato
        self.bande = ris.presenti
        self.indici = [ris.bande.index(b) for b in self.bande]
        self.rgb = [np.asarray(a_immagine(colora(b, grigio), lato), np.float32) for b in self.bande]

    def __len__(self):
        return len(self.bande)

    def quadro(self, t):
        """t da 0 a len-1: sfuma tra la banda floor(t) e la successiva."""
        n = len(self.bande)
        t = min(max(float(t), 0.0), n - 1)
        i = int(math.floor(t))
        f = t - i
        if i >= n - 1:
            i, f = n - 1, 0.0
        if f < 1e-3:
            arr = self.rgb[i]
            b = self.bande[i]
            titolo = b.titolo()
            pos = self.indici[i]
        else:
            arr = self.rgb[i] * (1 - f) + self.rgb[i + 1] * f
            b = self.bande[i] if f < 0.5 else self.bande[i + 1]
            titolo = b.titolo()
            pos = self.indici[i] * (1 - f) + self.indici[i + 1] * f
        base = Image.fromarray(np.clip(arr + 0.5, 0, 255).astype(np.uint8), "RGB")
        return disegna_quadro(base, self.ris, titolo, pos, sottotitolo=self.sottotitolo())

    def sottotitolo(self):
        return f"campo {self.ris.campo_arcmin:g}′ · SkyView (NASA/GSFC)"


def quadri_composizioni(ris, lato):
    out = []
    arc = composizione_arcobaleno(ris)
    if arc is not None:
        out.append(("arcobaleno_falsi_colori",
                     disegna_quadro(a_immagine(arc, lato), ris,
                                    "Arcobaleno: tutte le bande insieme, ognuna col suo colore",
                                    None, sottotitolo=f"campo {ris.campo_arcmin:g}′ · falsi colori")))
    tm, parti = composizione_tre_mondi(ris)
    if tm is not None:
        out.append(("tre_mondi",
                    disegna_quadro(a_immagine(tm, lato), ris,
                                   "Tre mondi: " + ", ".join(parti),
                                   None, sottotitolo=f"campo {ris.campo_arcmin:g}′ · falsi colori")))
    return out


# ---------------------------------------------------------------------------
# Salvataggi
# ---------------------------------------------------------------------------
def cartella_predefinita():
    casa = os.path.expanduser("~")
    for scr in ("Scrivania", "Desktop"):
        p = os.path.join(casa, scr, "Astronomia")
        if os.path.isdir(p):
            return os.path.join(p, "Arcobaleno")
    return os.path.join(casa, "Arcobaleno")


def salva_immagini(ris, cartella, lato=None, grigio=False, avviso=print):
    lato = lato or max(800, ris.pixel)
    os.makedirs(cartella, exist_ok=True)
    scritti = []
    sf = Sfogliatore(ris, lato, grigio)
    for k, b in enumerate(sf.bande):
        q = sf.quadro(k)
        prefisso = f"{sf.indici[k] + 1}_{b.chiave}_"
        nome = os.path.join(cartella, prefisso + nome_cartella(b.etichetta) + ".png")
        # l'immagine di questa banda da un'altra fonte (SkyView ↔ alta risoluzione) viene sostituita
        for vecchio in os.listdir(cartella):
            if vecchio.startswith(prefisso) and vecchio.endswith(".png") and os.path.join(cartella, vecchio) != nome:
                try:
                    os.remove(os.path.join(cartella, vecchio))
                except OSError:
                    pass
        q.save(nome, optimize=True)
        scritti.append(nome)
    for nome, q in quadri_composizioni(ris, lato):
        p = os.path.join(cartella, nome + ".png")
        q.save(p, optimize=True)
        scritti.append(p)
    scritti.append(scrivi_sh(ris, cartella))
    scritti.append(scrivi_info(ris, cartella))
    avviso(f"Salvati {len(scritti)} file in {cartella}")
    return scritti


def scrivi_sh(ris, cartella):
    """File .sh che scarica i FITS (stesso campo, stessa griglia) quando servono."""
    p = os.path.join(cartella, "scarica_fits.sh")
    pos = f"{ris.ra:.6f},{ris.dec:.6f}" if ris.ra is not None else ris.oggetto
    righe = [
        "#!/bin/bash",
        f"# Arcobaleno {VERSIONE} – scarica i FITS di {ris.oggetto} da SkyView (per AutoAstroPipe)",
        f"# {FIRMA}",
        f"# Creato il {ris.data:%d/%m/%Y %H:%M}. Campo {ris.campo_arcmin:g}′, griglia comune (TAN, J2000).",
        "# Uso:  bash scarica_fits.sh [pixel]      (predefinito: " + str(ris.pixel) + ")",
        "# Le immagini di SkyView escono già allineate (stesso centro, campo e pixel); i file",
        "# «alta risoluzione» sono gli originali degli archivi (Hubble, JWST, Chandra…), da allineare.",
        "",
        'CARTELLA="$(cd "$(dirname "$0")" && pwd)/fits"',
        f'PIXEL="${{1:-{ris.pixel}}}"',
        'mkdir -p "$CARTELLA"',
        "",
        "scarica() {",
        '    local nome="$1" url="$2"',
        '    echo "Scarico $nome…"',
        '    if curl -sS -L --max-time 300 --retry 2 -A "' + AGENTE + '" -o "$CARTELLA/$nome.fits" "$url" \\',
        '       && head -c 6 "$CARTELLA/$nome.fits" | grep -q SIMPLE; then',
        '        echo "  ok: $CARTELLA/$nome.fits"',
        "    else",
        '        echo "  ERRORE: $nome non scaricato (survey senza dati o SkyView non risponde)"',
        '        rm -f "$CARTELLA/$nome.fits"',
        "    fi",
        "}",
        "",
    ]
    campo_gradi = ris.campo_arcmin / 60.0
    for i, b in enumerate(ris.bande, 1):
        if b.alta:
            righe.append(f"# {i}. {b.nome}, {b.lunghezza} – ALTA RISOLUZIONE (file originali dell'archivio)")
            for j, c in enumerate(b.alta):
                nome = re.sub(r"[^\w.\-]+", "_", c.get("nome_file") or f"{i}_{b.chiave}_{j}.fits")
                righe.append(f'scarica "{os.path.splitext(nome)[0]}" "{c["url"]}"')
            sk = getattr(b, "skyview", None) or {}
            if sk.get("survey"):
                url = url_skyview(sk["survey"], pos, campo_gradi, 0).replace("Pixels=0", "Pixels=${PIXEL}")
                righe.append(f'# scarica "{i}_{b.chiave}_{nome_cartella(sk.get("etichetta") or "skyview")}" "{url}"')
            righe.append("")
            continue
        if b.presente:
            sv = [(b.survey, b.etichetta)] + [(x[0], x[1]) for x in b.d["survey"] if x[0] != b.survey]
            attiva = True
        else:
            sv = [(x[0], x[1]) for x in b.d["survey"]]
            attiva = False
        righe.append(f"# {i}. {b.nome}, {b.lunghezza}" + ("" if attiva else " – non disponibile al momento della ricerca"))
        for j, (s, e) in enumerate(sv):
            url = url_skyview(s, pos, campo_gradi, 0).replace("Pixels=0", "Pixels=${PIXEL}")
            nome = f"{i}_{b.chiave}_{nome_cartella(e)}"
            pref = "" if (attiva and j == 0) else "# "
            righe.append(f'{pref}scarica "{nome}" "{url}"')
        righe.append("")
    righe.append('echo "Fatto. I FITS sono in $CARTELLA"')
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(righe) + "\n")
    try:
        os.chmod(p, 0o755)
    except OSError:
        pass
    return p


def scrivi_info(ris, cartella):
    p = os.path.join(cartella, "info.txt")
    r = [f"Arcobaleno {VERSIONE} – {ris.oggetto}", FIRMA, "",
         f"Data: {ris.data:%d/%m/%Y %H:%M}",
         f"Campo: {ris.campo_arcmin:g}′ ({ris.pixel} × {ris.pixel} pixel, {ris.pixel_arcsec:.2f}″/pixel)"]
    if ris.ra is not None:
        r.append(f"Centro (J2000): AR {ris.ra:.6f}°, Dec {ris.dec:+.6f}°"
                 + (f" – {ris.risolto}" if getattr(ris, "risolto", "") else ""))
    r.append("Fonte: SkyView, NASA/GSFC (https://skyview.gsfc.nasa.gov)")
    r.append("")
    for i, b in enumerate(ris.bande, 1):
        if b.alta:
            r.append(f"{i}. {b.nome}, {b.lunghezza}: ALTA RISOLUZIONE – {b.messaggio}")
            for c in b.alta:
                r.append(f"     {c['telescopio']} {c['strumento']} {c['filtro']}, {c.get('data', '')}, "
                         f"pixel {c.get('scala_sorgente', 0):.2f}″ – {c['url']}")
        elif b.presente:
            r.append(f"{i}. {b.nome}, {b.lunghezza}: {b.etichetta} [{b.survey}] – "
                     f"copertura {b.info.get('copertura', 0) * 100:.0f}%")
        else:
            r.append(f"{i}. {b.nome}, {b.lunghezza}: non disponibile – {b.messaggio}")
    with open(p, "w", encoding="utf-8") as f:
        f.write("\n".join(r) + "\n")
    return p


# ---------------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------------
def ambiente_pulito():
    """Ambiente senza le librerie di PyInstaller (per ffmpeg, zenity, xdg-open)."""
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONPATH", "PYTHONHOME", "TCL_LIBRARY", "TK_LIBRARY"):
        orig = env.get(k + "_ORIG")
        if orig is not None:
            env[k] = orig
        elif getattr(sys, "frozen", False):
            env.pop(k, None)
    return env


def trova_ffmpeg():
    return shutil.which("ffmpeg")


def sequenza_video(n_bande, fps, sosta=1.3, sfuma=1.0, n_comp=2, sosta_comp=2.6):
    """Elenco di (tipo, valore): ('t', posizione) per le bande, ('c', (i, f)) per le composizioni."""
    seq = []
    for i in range(n_bande):
        seq += [("t", float(i))] * int(sosta * fps)
        if i < n_bande - 1:
            k = int(sfuma * fps)
            seq += [("t", i + (j + 1) / (k + 1)) for j in range(k)]
    # dissolvenza dall'ultima banda alla prima composizione, poi tra le composizioni
    k = int(sfuma * fps)
    for c in range(n_comp):
        seq += [("c", (c, (j + 1) / (k + 1))) for j in range(k)]
        seq += [("c", (c, 1.0))] * int(sosta_comp * fps)
    return seq


def crea_video(ris, percorso, lato=1080, fps=25, grigio=False, avviso=print, annulla=None, progresso=None):
    """Crea l'MP4 (ffmpeg) o, se ffmpeg manca, una GIF animata. Restituisce il percorso scritto."""
    sf = Sfogliatore(ris, lato, grigio)
    if len(sf) == 0:
        raise ValueError("nessuna banda disponibile")
    comp = quadri_composizioni(ris, lato)
    comp_img = [q for _, q in comp]
    seq = sequenza_video(len(sf), fps, n_comp=len(comp_img))
    ultimo = sf.quadro(len(sf) - 1)
    W, H = ultimo.size
    W2, H2 = W // 2 * 2, H // 2 * 2

    def quadro(voce):
        tipo, v = voce
        if tipo == "t":
            return sf.quadro(v)
        c, f = v
        prima = ultimo if c == 0 else comp_img[c - 1]
        if f >= 1.0:
            return comp_img[c]
        return Image.blend(prima, comp_img[c], f)

    ff = trova_ffmpeg()
    totale = len(seq)
    if ff and percorso.lower().endswith(".mp4"):
        cmd = [ff, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{W2}x{H2}", "-r", str(fps), "-i", "-",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", percorso]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=ambiente_pulito())
        cache = {}
        try:
            for n, voce in enumerate(seq):
                if annulla is not None and annulla.is_set():
                    raise Annullato()
                chiave = (voce[0], round(voce[1], 4) if voce[0] == "t" else voce[1])
                if chiave not in cache:
                    cache.clear()
                    q = quadro(voce)
                    if q.size != (W2, H2):
                        q = q.crop((0, 0, W2, H2))
                    cache[chiave] = q.tobytes()
                p.stdin.write(cache[chiave])
                if progresso and n % 10 == 0:
                    progresso(n / totale)
            p.stdin.close()
            err = p.stderr.read().decode("utf-8", "replace")
            if p.wait() != 0:
                raise RuntimeError("ffmpeg: " + err.strip()[-300:])
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
            raise
        if progresso:
            progresso(1.0)
        avviso(f"Video creato: {percorso}")
        return percorso
    # ripiego: GIF animata più piccola
    gif = os.path.splitext(percorso)[0] + ".gif"
    avviso("ffmpeg non trovato: creo una GIF animata al posto dell'MP4")
    passo = 2
    quadri = []
    for n, voce in enumerate(seq[::passo]):
        if annulla is not None and annulla.is_set():
            raise Annullato()
        q = quadro(voce).resize((W2 // 2, H2 // 2), Image.LANCZOS)
        quadri.append(q.convert("P", palette=Image.ADAPTIVE, colors=255))
        if progresso and n % 10 == 0:
            progresso(n * passo / totale)
    quadri[0].save(gif, save_all=True, append_images=quadri[1:], duration=int(1000 * passo / fps), loop=0)
    if progresso:
        progresso(1.0)
    avviso(f"GIF creata: {gif}")
    return gif


# ---------------------------------------------------------------------------
# Dati di prova (autotest senza rete)
# ---------------------------------------------------------------------------
def dati_di_prova(oggetto="Galassia di prova", campo_arcmin=15.0, pixel=400, seme=82):
    """Sei bande sintetiche con forme diverse, per provare tutto senza rete."""
    rng = np.random.default_rng(seme)
    ris = Risultato(oggetto, campo_arcmin, pixel)
    ris.ra, ris.dec = 148.96969, 69.67938
    n = pixel
    yy, xx = np.mgrid[0:n, 0:n] / n - 0.5
    ang = math.radians(25)
    u = xx * math.cos(ang) + yy * math.sin(ang)
    v = -xx * math.sin(ang) + yy * math.cos(ang)
    disco = np.exp(-((u / 0.18) ** 2 + (v / 0.05) ** 2))
    nucleo = np.exp(-((u / 0.03) ** 2 + (v / 0.02) ** 2))
    vento = np.exp(-((u / 0.06) ** 2 + (v / 0.25) ** 2)) * (np.abs(v) > 0.03)
    stelle = np.zeros((n, n))
    for _ in range(60):
        i, j = rng.integers(0, n, 2)
        stelle[i, j] = rng.uniform(1, 30)
    if ndimage is not None:
        stelle = ndimage.gaussian_filter(stelle, 1.2)
    forme = {
        "radio": 4 * nucleo + 0.6 * vento,
        "ir_medio": 6 * nucleo + 1.5 * vento + 0.5 * disco,
        "ir_vicino": 2 * disco + 3 * nucleo + stelle,
        "visibile": 2 * disco * (1 - 0.6 * np.exp(-(v / 0.012) ** 2)) + stelle,
        "uv": 1.2 * disco * rng.uniform(0.3, 1.0, (n, n)) + 0.6 * vento,
        "x": 3 * nucleo + 1.2 * vento + rng.poisson(0.2, (n, n)),
    }
    for b in ris.bande:
        a = forme[b.chiave] + rng.normal(0, 0.03, (n, n))
        if b.chiave == "uv":   # una parte del campo senza dati, come ai bordi di GALEX
            a[(xx + 0.5) ** 2 + (yy + 0.5) ** 2 < 0.12] = 0.0
        if b.chiave == "radio":  # banda mancante: verifica che il programma la salti
            continue
        img, scop, info = prepara_banda(a, 0.0, ris.pixel_arcsec)
        b.img, b.scoperto, b.info = img, scop, info
        b.survey, b.etichetta = b.d["survey"][0][0], b.d["survey"][0][1] + " (prova)"
        b.url = url_skyview(b.survey, ris.oggetto, campo_arcmin / 60, pixel)
        b.messaggio = "dati di prova"
    ris.bande[0].messaggio = "assente nella prova (verifica del salto di banda)"
    return ris
