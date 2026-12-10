# -*- coding: utf-8 -*-
"""
Arcobaleno 2.1 – lo stesso oggetto dal radio ai raggi X.

Scrivi il nome di un oggetto (es. «M 82»), premi «Scarica da SkyView»: il
programma scarica sei bande già allineate, le salva come PNG con le composizioni
a falsi colori e un file .sh per i FITS, e ti fa sfogliare lo spettro con un
cursore. «Crea video» produce un MP4 che attraversa lo spettro.

Uso:
    python3 arcobaleno.py                 finestra normale
    python3 arcobaleno.py --autotest      prova completa senza rete (con finestra)
    python3 arcobaleno.py --autotest-rete prova vera con SkyView (M 82)

© 2026 Edoardo Battistel
"""
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import numpy as np

import motore_arcobaleno as M

FIRMA = M.FIRMA
VERSIONE = M.VERSIONE
CLASSE = "Arcobaleno"          # Tk la dichiara così: StartupWMClass=Arcobaleno
IMPOSTAZIONI = os.path.expanduser("~/.arcobaleno.json")
DIMENSIONI_TESTO = ["100 %", "125 %", "150 %", "175 %", "200 %"]


def risorsa(nome):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, nome)


def carica_impostazioni():
    try:
        with open(IMPOSTAZIONI, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def salva_impostazioni(d):
    try:
        with open(IMPOSTAZIONI, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def scegli_cartella(iniziale, genitore=None):
    """Finestra GNOME (zenity) con ripiego su Tk."""
    z = shutil.which("zenity") if sys.platform.startswith("linux") else None
    if z:
        try:
            r = subprocess.run([z, "--file-selection", "--directory",
                                "--title=Cartella dove salvare le immagini di Arcobaleno",
                                f"--filename={iniziale.rstrip('/')}/"],
                               capture_output=True, text=True, env=M.ambiente_pulito(), timeout=600)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
            if r.returncode == 1:
                return None
        except Exception:
            pass
    from tkinter import filedialog
    return filedialog.askdirectory(initialdir=iniziale, parent=genitore) or None


def apri_cartella(p):
    try:
        if sys.platform.startswith("win"):
            os.startfile(p)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p], env=M.ambiente_pulito(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return str(e)
    return None


class App:
    VISTE = [("bande", "Sfoglia le bande"), ("arcobaleno", "Arcobaleno (falsi colori)"),
             ("tre_mondi", "Tre mondi (IR · visibile · X)")]

    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.imp = carica_impostazioni()
        self.coda = queue.Queue()
        self.ris = None
        self.sf = None              # Sfogliatore per la dimensione attuale
        self.comp = {}              # composizioni già disegnate
        self.lato = 0
        self.foto = None
        self.annulla = threading.Event()
        self.lavoro = None          # thread in corso
        self.ridisegno_in_attesa = False
        self.riproduzione = None
        self.cartella_oggetto = None

        root.title(f"Arcobaleno {VERSIONE} – dal radio ai raggi X   ·   {FIRMA}")
        try:
            from PIL import ImageTk, Image
            self._icona = ImageTk.PhotoImage(Image.open(risorsa("arcobaleno.png")))
            root.iconphoto(True, self._icona)
        except Exception:
            pass
        root.geometry(self.imp.get("geometria", "1280x900"))
        root.minsize(900, 650)

        self.v_oggetto = tk.StringVar(value=self.imp.get("oggetto", "M 82"))
        self.v_campo = tk.StringVar(value=str(self.imp.get("campo", 15)))
        self.v_pixel = tk.StringVar(value=str(self.imp.get("pixel", 800)))
        self.v_testo = tk.StringVar(value=self.imp.get("testo", "150 %"))
        self.v_vista = tk.StringVar(value="bande")
        self.v_grigio = tk.BooleanVar(value=False)
        self.v_t = tk.DoubleVar(value=0.0)
        self.v_stato = tk.StringVar(value="Scrivi un oggetto e premi «Scarica da SkyView».")
        self.cartella = self.imp.get("cartella", M.cartella_predefinita())

        self._costruisci()
        self.imposta_testo()
        root.protocol("WM_DELETE_WINDOW", self.chiudi)
        root.after(100, self._controlla_coda)

    # ------------------------------------------------------------------ interfaccia
    def _costruisci(self):
        tk, ttk = self.tk, self.ttk
        r = self.root
        r.columnconfigure(0, weight=1)
        r.rowconfigure(1, weight=1)

        alto = ttk.Frame(r, padding=(10, 8))
        alto.grid(row=0, column=0, sticky="ew")
        ttk.Label(alto, text="Oggetto:").pack(side="left")
        e = ttk.Entry(alto, textvariable=self.v_oggetto, width=16)
        e.pack(side="left", padx=(4, 12))
        e.bind("<Return>", lambda _e: self.scarica())
        ttk.Label(alto, text="Campo (′):").pack(side="left")
        ttk.Spinbox(alto, from_=2, to=120, increment=1, textvariable=self.v_campo, width=5).pack(side="left", padx=(4, 12))
        ttk.Label(alto, text="Pixel:").pack(side="left")
        ttk.Combobox(alto, values=["400", "600", "800", "1000", "1200"], textvariable=self.v_pixel,
                     width=6, state="readonly").pack(side="left", padx=(4, 12))
        self.b_scarica = ttk.Button(alto, text="Scarica da SkyView", command=self.scarica)
        self.b_scarica.pack(side="left", padx=4)
        self.b_annulla = ttk.Button(alto, text="Annulla", command=self.annulla_lavoro, state="disabled")
        self.b_annulla.pack(side="left", padx=4)
        self.b_riprova = ttk.Button(alto, text="Riprova le mancanti", command=self.riprova, state="disabled")
        self.b_riprova.pack(side="left", padx=4)
        self.b_alta = ttk.Button(alto, text="Alta risoluzione…", command=self.alta, state="disabled")
        self.b_alta.pack(side="left", padx=4)
        cb = ttk.Combobox(alto, values=DIMENSIONI_TESTO, textvariable=self.v_testo, width=7, state="readonly")
        cb.pack(side="right")
        cb.bind("<<ComboboxSelected>>", lambda _e: self.imposta_testo())
        ttk.Label(alto, text="Dimensione testo:").pack(side="right", padx=(12, 4))

        centro = ttk.Frame(r, padding=(10, 0))
        centro.grid(row=1, column=0, sticky="nsew")
        centro.columnconfigure(0, weight=1)
        centro.rowconfigure(0, weight=1)
        self.tela = tk.Canvas(centro, bg="#0c0c12", highlightthickness=0)
        self.tela.grid(row=0, column=0, sticky="nsew")
        self.tela.bind("<Configure>", lambda _e: self.richiedi_ridisegno(ricalcola=True))

        # pannello delle bande a destra, che scorre se non ci sta (testo grande)
        contenitore = ttk.Frame(centro, padding=(12, 0, 0, 0))
        contenitore.grid(row=0, column=1, sticky="ns")
        contenitore.rowconfigure(0, weight=1)
        self.tela_lato = tk.Canvas(contenitore, highlightthickness=0, bd=0, width=380)
        self.tela_lato.grid(row=0, column=0, sticky="ns")
        sb_lato = ttk.Scrollbar(contenitore, orient="vertical", command=self.tela_lato.yview)
        sb_lato.grid(row=0, column=1, sticky="ns")
        self.tela_lato.configure(yscrollcommand=sb_lato.set)
        lato = ttk.Frame(self.tela_lato)
        self.lato = lato
        self._id_lato = self.tela_lato.create_window(0, 0, window=lato, anchor="nw")
        lato.bind("<Configure>", lambda _e: self._adatta_lato())
        for w in (self.tela_lato, lato):
            w.bind("<Button-4>", lambda _e: self.tela_lato.yview_scroll(-2, "units"))
            w.bind("<Button-5>", lambda _e: self.tela_lato.yview_scroll(2, "units"))
            w.bind("<MouseWheel>", lambda e: self.tela_lato.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        ttk.Label(lato, text="Bande", style="Titolo.TLabel").pack(anchor="w")
        self.righe_bande = []
        for b in M.BANDE:
            fr = ttk.Frame(lato)
            fr.pack(anchor="w", fill="x", pady=3)
            q = tk.Canvas(fr, width=18, height=18, highlightthickness=0, bg="#%02x%02x%02x" % b["colore"])
            q.pack(side="left", padx=(0, 8), anchor="n", pady=4)
            testi = ttk.Frame(fr)
            testi.pack(side="left", fill="x")
            l1 = ttk.Label(testi, text=f"{b['nome']} – {b['lunghezza']}")
            l1.pack(anchor="w")
            l2 = ttk.Label(testi, text="–", style="Piccolo.TLabel", wraplength=330)
            l2.pack(anchor="w")
            self.righe_bande.append((q, l1, l2))
        ttk.Separator(lato).pack(fill="x", pady=8)
        self.l_cartella = ttk.Label(lato, text="", style="Piccolo.TLabel", wraplength=330)
        self.l_cartella.pack(anchor="w")

        # cursore
        basso = ttk.Frame(r, padding=(10, 6, 10, 0))
        basso.grid(row=2, column=0, sticky="ew")
        basso.columnconfigure(1, weight=1)
        self.b_play = ttk.Button(basso, text="▶ Sfoglia", command=self.riproduci, state="disabled")
        self.b_play.grid(row=0, column=0, padx=(0, 10))
        self.cursore = tk.Scale(basso, from_=0, to=5, resolution=0.01, orient="horizontal",
                                variable=self.v_t, showvalue=False, command=lambda _v: self._mosso(),
                                state="disabled", sliderlength=40, width=22)
        self.cursore.grid(row=0, column=1, sticky="ew")
        self.l_scala = ttk.Label(basso, text="radio  ←  →  raggi X", style="Piccolo.TLabel")
        self.l_scala.grid(row=1, column=1, sticky="ew")

        # vista e azioni: pulsanti grandi che crescono col testo
        riga = ttk.Frame(r, padding=(10, 6))
        riga.grid(row=3, column=0, sticky="ew")
        ttk.Label(riga, text="Vista:", style="Titolo.TLabel").pack(side="left", padx=(0, 8))
        self.pulsanti_vista = []
        for k, t in self.VISTE:
            b = tk.Radiobutton(riga, text=t, value=k, variable=self.v_vista, indicatoron=False,
                               command=lambda: self.richiedi_ridisegno(), padx=12, pady=4,
                               selectcolor="#f2d27a", relief="raised", bd=2, cursor="hand2")
            b.pack(side="left", padx=2)
            self.pulsanti_vista.append(b)
        self.b_grigio = tk.Checkbutton(riga, text="Bianco e nero", variable=self.v_grigio, indicatoron=False,
                                       command=lambda: self.richiedi_ridisegno(ricalcola=True, forza=True),
                                       padx=12, pady=4, selectcolor="#c8c8c8", relief="raised", bd=2,
                                       cursor="hand2")
        self.b_grigio.pack(side="left", padx=(12, 2))
        self.barra = ttk.Progressbar(riga, mode="determinate", maximum=1.0, length=160)
        self.barra.pack(side="right", padx=(8, 0))
        ttk.Button(riga, text="Cambia cartella…", command=self.cambia_cartella).pack(side="right", padx=2)
        self.b_apri = ttk.Button(riga, text="Apri la cartella", command=self.apri, state="disabled")
        self.b_apri.pack(side="right", padx=2)
        self.b_video = ttk.Button(riga, text="Crea video (MP4)", command=self.video, state="disabled")
        self.b_video.pack(side="right", padx=2)

        fl = ttk.Frame(r, padding=(10, 0, 10, 4))
        fl.grid(row=4, column=0, sticky="ew")
        fl.columnconfigure(0, weight=1)
        self.registro = tk.Text(fl, height=4, wrap="word", bg="#15151c", fg="#d8d8e0",
                                insertbackground="#ffffff", relief="flat")
        self.registro.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(fl, command=self.registro.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.registro.configure(yscrollcommand=sb.set, state="disabled")

        st = ttk.Frame(r, padding=(10, 2, 10, 6))
        st.grid(row=5, column=0, sticky="ew")
        ttk.Label(st, textvariable=self.v_stato).pack(side="left")
        ttk.Label(st, text=FIRMA, style="Firma.TLabel").pack(side="right")
        self._aggiorna_cartella()

    def _adatta_lato(self):
        """Larghezza del pannello delle bande = quella del contenuto; area di scorrimento aggiornata."""
        try:
            self.tela_lato.configure(scrollregion=self.tela_lato.bbox("all"),
                                     width=self.lato.winfo_reqwidth())
        except Exception:
            pass

    def imposta_testo(self):
        from tkinter import font as tkfont
        try:
            s = int(self.v_testo.get().split()[0]) / 100.0
        except Exception:
            s = 1.5
        base = round(10 * s)
        self._scala_testo = s
        for nome in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont",
                     "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"):
            try:
                tkfont.nametofont(nome).configure(size=base)
            except Exception:
                pass
        try:
            tkfont.nametofont("TkFixedFont").configure(size=round(9 * s))
        except Exception:
            pass
        fam = tkfont.nametofont("TkDefaultFont").actual("family")
        fisso = tkfont.nametofont("TkFixedFont").actual("family")
        self.famiglia = fam
        st = self.ttk.Style(self.root)
        st.configure("Titolo.TLabel", font=(fam, round(11 * s), "bold"))
        st.configure("Piccolo.TLabel", font=(fam, round(8.5 * s)))
        st.configure("Firma.TLabel", font=(fam, round(9 * s)), foreground="#8a6d1d")
        self.registro.configure(font=(fisso, round(8.5 * s)))
        self.cursore.configure(width=round(15 * s), sliderlength=round(28 * s))
        q = round(12 * s)
        for c, _, l2 in self.righe_bande:
            c.configure(width=q, height=q)
            l2.configure(wraplength=round(250 * s))
        self.l_cartella.configure(wraplength=round(240 * s))
        for b in self.pulsanti_vista + [self.b_grigio]:
            b.configure(font=(fam, base), padx=round(8 * s), pady=round(3 * s))
        self.root.after_idle(self._adatta_lato)
        self.imp["testo"] = self.v_testo.get()

    # ------------------------------------------------------------------ registro e coda
    def scrivi(self, testo):
        self.registro.configure(state="normal")
        self.registro.insert("end", time.strftime("%H:%M:%S  ") + testo + "\n")
        self.registro.see("end")
        self.registro.configure(state="disabled")

    def _controlla_coda(self):
        try:
            while True:
                tipo, val = self.coda.get_nowait()
                if tipo == "log":
                    self.scrivi(val)
                elif tipo == "prog":
                    self.barra["value"] = val
                elif tipo == "stato":
                    self.v_stato.set(val)
                elif tipo == "candidati":
                    self._dialogo_alta(val)
                elif tipo == "scaricato":
                    self._scaricato(val)
                elif tipo == "video":
                    self._fine_lavoro()
                    self.scrivi(f"Video pronto: {val}")
                    self.v_stato.set("Video pronto: " + os.path.basename(val))
                elif tipo == "errore":
                    self._fine_lavoro()
                    self.scrivi("ERRORE: " + val)
                    self.v_stato.set("Errore: vedi il registro qui sotto")
                elif tipo == "nome":
                    self._fine_lavoro()
                    self.scrivi(val)
                    self.v_stato.set("Oggetto non trovato: vedi il registro qui sotto")
                elif tipo == "annullato":
                    self._fine_lavoro()
                    self.scrivi("Annullato.")
                    self.v_stato.set("Annullato.")
        except queue.Empty:
            pass
        try:
            self.root.after(100, self._controlla_coda)
        except Exception:
            pass

    def _inizio_lavoro(self, testo):
        self.annulla.clear()
        self.b_scarica.configure(state="disabled")
        self.b_riprova.configure(state="disabled")
        self.b_alta.configure(state="disabled")
        self.b_video.configure(state="disabled")
        self.b_annulla.configure(state="normal")
        self.barra["value"] = 0
        self.v_stato.set(testo)

    def _fine_lavoro(self):
        self.lavoro = None
        try:
            self.barra.stop()
            self.barra.configure(mode="determinate")
        except Exception:
            pass
        self.b_scarica.configure(state="normal")
        self.b_annulla.configure(state="disabled")
        if self.ris is not None and self.ris.presenti:
            self.b_video.configure(state="normal")
        mancano = self.ris is not None and len(self.ris.presenti) < len(self.ris.bande)
        self.b_riprova.configure(state="normal" if mancano else "disabled")
        ok = self.ris is not None and bool(self.ris.presenti) and self.ris.ra is not None
        self.b_alta.configure(state="normal" if ok else "disabled")

    def riprova(self):
        """Riprova solo le bande mancanti dello stesso oggetto (stesso campo e pixel)."""
        if self.lavoro is not None or self.ris is None:
            return
        ris = self.ris
        self._inizio_lavoro(f"Riprovo le bande mancanti di {ris.oggetto}…")
        self.barra.configure(mode="indeterminate")
        self.barra.start(30)

        def lavoro():
            try:
                M.scarica_mancanti(ris, avviso=lambda s: self.coda.put(("log", s)), annulla=self.annulla)
                if ris.presenti:
                    cart = getattr(ris, "cartella", None) or os.path.join(self.cartella, M.nome_cartella(ris.oggetto))
                    M.salva_immagini(ris, cart, avviso=lambda s: self.coda.put(("log", s)))
                    ris.cartella = cart
                self.coda.put(("scaricato", ris))
            except M.Annullato:
                self.coda.put(("annullato", None))
            except Exception as e:
                self.coda.put(("errore", f"{e}\n{traceback.format_exc()}"))

        self.lavoro = threading.Thread(target=lavoro, daemon=True)
        self.lavoro.start()

    def annulla_lavoro(self):
        self.annulla.set()
        self.v_stato.set("Annullo…")

    # ------------------------------------------------------------------ alta risoluzione
    def alta(self):
        """Cerca negli archivi (MAST, HEASARC) immagini migliori delle bande di SkyView."""
        if self.lavoro is not None or self.ris is None or not self.ris.presenti:
            return
        import alta_risoluzione as A
        ris = self.ris
        self._inizio_lavoro(f"Cerco immagini ad alta risoluzione di {ris.oggetto} (MAST e HEASARC)…")
        self.barra.configure(mode="indeterminate")
        self.barra.start(30)

        def lavoro():
            try:
                per_banda = A.cerca_candidati(ris, avviso=lambda s: self.coda.put(("log", s)), annulla=self.annulla)
                self.coda.put(("candidati", per_banda))
            except M.Annullato:
                self.coda.put(("annullato", None))
            except Exception as e:
                self.coda.put(("errore", f"{e}\n{traceback.format_exc()}"))

        self.lavoro = threading.Thread(target=lavoro, daemon=True)
        self.lavoro.start()

    def _dialogo_alta(self, per_banda):
        """Tabella dei file possibili: si spuntano quelli da scaricare (si vede la dimensione)."""
        import alta_risoluzione as A
        tk, ttk = self.tk, self.ttk
        self._fine_lavoro()
        if not per_banda:
            self.v_stato.set("Negli archivi non ci sono immagini migliori di SkyView per questo campo.")
            self.scrivi("Alta risoluzione: nessun file utile trovato.")
            return
        s = getattr(self, "_scala_testo", 1.5)
        fam = getattr(self, "famiglia", "Sans")
        d = tk.Toplevel(self.root)
        d.title(f"Alta risoluzione – {self.ris.oggetto}   ·   {FIRMA}")
        d.transient(self.root)
        d.geometry(f"{round(900 * s)}x{round(420 * s)}")
        st = ttk.Style(d)
        st.configure("Alta.Treeview", rowheight=round(20 * s), font=(fam, round(10 * s)))
        st.configure("Alta.Treeview.Heading", font=(fam, round(10 * s), "bold"))
        ttk.Label(d, text="Spunta i file da scaricare (clic sulla riga). Vengono riproiettati sul campo di "
                          "SkyView e poi cancellati.", wraplength=round(860 * s)).pack(anchor="w", padx=10, pady=(8, 4))
        colonne = [("sel", "✔", 4), ("banda", "Banda", 14), ("tel", "Telescopio", 11), ("strum", "Strumento · filtro", 22),
                   ("lung", "λ", 9), ("cop", "Copre", 7), ("dim", "Dimensione", 11), ("data", "Data", 11)]
        fr = ttk.Frame(d)
        fr.pack(fill="both", expand=True, padx=10)
        albero = ttk.Treeview(fr, columns=[c for c, _, _ in colonne], show="headings", style="Alta.Treeview")
        for c, t, w in colonne:
            albero.heading(c, text=t)
            albero.column(c, width=round(w * 9 * s), anchor="center" if c in ("sel", "cop") else "w")
        sb = ttk.Scrollbar(fr, orient="vertical", command=albero.yview)
        albero.configure(yscrollcommand=sb.set)
        albero.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        righe = {}
        nomi = {b.chiave: b.nome for b in self.ris.bande}
        for b in M.BANDE:
            for c in per_banda.get(b["chiave"], []):
                cop = "?" if c["copertura"] is None else f"{c['copertura'] * 100:.0f}%"
                dim = A.formatta_dimensione(c["dimensione"]) + (" ~" if c.get("nota") else "")
                iid = albero.insert("", "end", values=(
                    "✔" if c["scelto"] else "", nomi[b["chiave"]], c["telescopio"],
                    f"{c['strumento']} · {c['filtro']}", c["lunghezza"], cop, dim, c["data"]))
                righe[iid] = c
        l_tot = ttk.Label(d, text="")
        l_tot.pack(anchor="w", padx=10, pady=4)

        def aggiorna():
            sel = [c for c in righe.values() if c["scelto"]]
            tot = sum(c["dimensione"] or 0 for c in sel)
            l_tot.configure(text=f"Spuntati: {len(sel)} file, in tutto {A.formatta_dimensione(tot)}"
                                 + (" (alcune dimensioni sono sconosciute)" if any(c["dimensione"] is None for c in sel) else ""))

        def clic(ev):
            iid = albero.identify_row(ev.y)
            if iid in righe:
                c = righe[iid]
                c["scelto"] = not c["scelto"]
                albero.set(iid, "sel", "✔" if c["scelto"] else "")
                aggiorna()

        albero.bind("<Button-1>", clic)
        aggiorna()
        bf = ttk.Frame(d)
        bf.pack(fill="x", padx=10, pady=(0, 10))

        def vai():
            scelti = [c for c in righe.values() if c["scelto"]]
            if not scelti:
                l_tot.configure(text="Non hai spuntato nessun file.")
                return
            d.destroy()
            self._applica_alta(scelti)

        def torna():
            n = A.torna_a_skyview(self.ris)
            d.destroy()
            if n:
                self._risalva(f"Tornato a SkyView per {n} bande.")

        ttk.Button(bf, text="Scarica e usa i file spuntati", command=vai).pack(side="left")
        if any(getattr(b, "alta", None) for b in self.ris.bande):
            ttk.Button(bf, text="Torna a SkyView", command=torna).pack(side="left", padx=8)
        ttk.Button(bf, text="Chiudi", command=d.destroy).pack(side="right")
        self._dialogo = d

    def _applica_alta(self, scelti):
        import alta_risoluzione as A
        ris = self.ris
        self._inizio_lavoro(f"Scarico {len(scelti)} file ad alta risoluzione…")

        def pr(f, testo):
            self.coda.put(("prog", f))
            self.coda.put(("stato", testo))

        def lavoro():
            try:
                A.applica(ris, scelti, avviso=lambda s: self.coda.put(("log", s)), annulla=self.annulla, progresso=pr)
                cart = getattr(ris, "cartella", None) or os.path.join(self.cartella, M.nome_cartella(ris.oggetto))
                M.salva_immagini(ris, cart, avviso=lambda s: self.coda.put(("log", s)))
                ris.cartella = cart
                self.coda.put(("scaricato", ris))
            except M.Annullato:
                self.coda.put(("annullato", None))
            except Exception as e:
                self.coda.put(("errore", f"{e}\n{traceback.format_exc()}"))

        self.lavoro = threading.Thread(target=lavoro, daemon=True)
        self.lavoro.start()

    def _risalva(self, testo):
        ris = self.ris
        cart = getattr(ris, "cartella", None) or os.path.join(self.cartella, M.nome_cartella(ris.oggetto))
        try:
            M.salva_immagini(ris, cart, avviso=self.scrivi)
        except Exception as e:
            self.scrivi(f"Non riesco a salvare: {e}")
        self.scrivi(testo)
        self.mostra(ris)
        self.v_stato.set(testo)

    # ------------------------------------------------------------------ azioni
    def scarica(self):
        if self.lavoro is not None:
            return
        ogg = self.v_oggetto.get().strip()
        if not ogg:
            self.v_stato.set("Scrivi il nome di un oggetto (es. M 82) o le coordinate «AR, Dec» in gradi.")
            return
        try:
            campo = float(self.v_campo.get().replace(",", "."))
            if not 0.5 <= campo <= 300:
                raise ValueError
        except ValueError:
            self.v_stato.set("Campo non valido: scrivi un numero di primi tra 1 e 300.")
            return
        pixel = int(self.v_pixel.get())
        self.imp.update(oggetto=ogg, campo=campo, pixel=pixel)
        salva_impostazioni(self.imp)
        self._inizio_lavoro(f"Scarico {ogg} da SkyView… (fino a qualche minuto)")
        self.barra.configure(mode="indeterminate")
        self.barra.start(30)

        def lavoro():
            try:
                ris = M.scarica_tutto(ogg, campo, pixel, avviso=lambda s: self.coda.put(("log", s)),
                                      annulla=self.annulla)
                if ris.presenti:
                    cart = os.path.join(self.cartella, M.nome_cartella(ogg))
                    M.salva_immagini(ris, cart, grigio=False, avviso=lambda s: self.coda.put(("log", s)))
                    ris.cartella = cart
                self.coda.put(("scaricato", ris))
            except M.NomeNonTrovato as e:
                self.coda.put(("nome", str(e)))
            except M.Annullato:
                self.coda.put(("annullato", None))
            except Exception as e:
                self.coda.put(("errore", f"{e}\n{traceback.format_exc()}"))

        self.lavoro = threading.Thread(target=lavoro, daemon=True)
        self.lavoro.start()

    def _scaricato(self, ris):
        self.barra.stop()
        self.barra.configure(mode="determinate")
        self.barra["value"] = 1.0
        self.mostra(ris)
        self._fine_lavoro()
        if any(b.occupato and not b.presente for b in ris.bande):
            self.v_stato.set(f"{ris.oggetto}: {len(ris.presenti)} bande su 6 – SkyView sovraccarico: «Riprova le mancanti» fra qualche minuto.")
        elif ris.presenti:
            self.v_stato.set(f"{ris.oggetto}: {len(ris.presenti)} bande su 6. Muovi il cursore per sfogliare lo spettro.")
        else:
            self.v_stato.set(f"{ris.oggetto}: nessuna banda disponibile (nome non riconosciuto o SkyView non risponde?).")

    def mostra(self, ris):
        """Carica un risultato nella finestra (usato anche dall'autotest)."""
        self.ris = ris
        self.sf = None
        self.comp = {}
        self.cartella_oggetto = getattr(ris, "cartella", None)
        for (q, l1, l2), b in zip(self.righe_bande, ris.bande):
            l1.configure(text=f"{b.nome} – {b.lunghezza}")
            if getattr(b, "alta", None):
                l2.configure(text=f"{b.etichetta} – {b.messaggio}")
            elif b.presente:
                l2.configure(text=f"{b.etichetta} – copertura {b.info.get('copertura', 0) * 100:.0f}%")
                q.configure(bg="#%02x%02x%02x" % b.colore)
            else:
                l2.configure(text="non disponibile" + (": nessuna survey la copre" if "nessuna" in b.messaggio else f": {b.messaggio}"))
                q.configure(bg="#444444")
        n = len(ris.presenti)
        if n:
            self.cursore.configure(state="normal", to=max(n - 1, 0.01))
            self.b_play.configure(state="normal" if n > 1 else "disabled")
            self.b_video.configure(state="normal")
            self.l_scala.configure(text="   →   ".join(b.breve for b in ris.presenti))
        else:
            self.cursore.configure(state="disabled")
            self.b_play.configure(state="disabled")
        self.b_apri.configure(state="normal" if self.cartella_oggetto else "disabled")
        self.b_alta.configure(state="normal" if n and ris.ra is not None and self.lavoro is None else "disabled")
        self.v_t.set(0.0)
        self.richiedi_ridisegno(ricalcola=True, forza=True)

    def _mosso(self):
        if self.v_vista.get() != "bande":
            self.v_vista.set("bande")
        self.richiedi_ridisegno()

    def richiedi_ridisegno(self, ricalcola=False, forza=False):
        if forza:
            self.lato = 0
        if ricalcola:
            self._ricalcola = True
        if not self.ridisegno_in_attesa:
            self.ridisegno_in_attesa = True
            self.root.after(30 if not ricalcola else 150, self._ridisegna)

    def _ridisegna(self):
        from PIL import ImageTk
        self.ridisegno_in_attesa = False
        c = self.tela
        c.delete("all")
        w, h = max(c.winfo_width(), 50), max(c.winfo_height(), 50)
        if self.ris is None or not self.ris.presenti:
            c.create_text(w / 2, h / 2, fill="#9090a0", font=(getattr(self, "famiglia", "Sans"), 16),
                          text="Nessuna immagine.\nScrivi un oggetto (es. M 82) e premi «Scarica da SkyView».",
                          justify="center")
            return
        lato = int(min(w, h / 1.17)) // 2 * 2
        lato = max(lato, 200)
        if getattr(self, "_ricalcola", False) and (abs(lato - self.lato) > 8 or self.sf is None):
            self.lato = lato
            self.sf = M.Sfogliatore(self.ris, lato, grigio=self.v_grigio.get())
            self.comp = {}
        self._ricalcola = False
        if self.sf is None:
            self.lato = lato
            self.sf = M.Sfogliatore(self.ris, lato, grigio=self.v_grigio.get())
        vista = self.v_vista.get()
        if vista == "bande":
            img = self.sf.quadro(self.v_t.get())
        else:
            if not self.comp:
                self.comp = dict(M.quadri_composizioni(self.ris, self.lato))
            nome = "arcobaleno_falsi_colori" if vista == "arcobaleno" else "tre_mondi"
            img = self.comp.get(nome)
            if img is None:
                c.create_text(w / 2, h / 2, fill="#9090a0", text="Composizione non disponibile (servono più bande).")
                return
        self.foto = ImageTk.PhotoImage(img)
        c.create_image(w / 2, h / 2, image=self.foto, anchor="center")

    def riproduci(self):
        if self.ris is None or len(self.ris.presenti) < 2:
            return
        if self.riproduzione is not None:
            self.riproduzione = None
            self.b_play.configure(text="▶ Sfoglia")
            return
        self.v_vista.set("bande")
        n = len(self.ris.presenti) - 1
        inizio = time.time()
        durata = n * 1.6
        if self.v_t.get() >= n - 0.01:
            self.v_t.set(0)
        partenza = self.v_t.get()
        self.riproduzione = inizio
        self.b_play.configure(text="■ Ferma")

        def passo():
            if self.riproduzione != inizio:
                return
            t = partenza + (time.time() - inizio) / durata * n
            if t >= n:
                self.v_t.set(n)
                self.richiedi_ridisegno()
                self.riproduzione = None
                self.b_play.configure(text="▶ Sfoglia")
                return
            self.v_t.set(t)
            self.richiedi_ridisegno()
            self.root.after(40, passo)

        passo()

    def video(self):
        if self.ris is None or not self.ris.presenti or self.lavoro is not None:
            return
        cart = self.cartella_oggetto or os.path.join(self.cartella, M.nome_cartella(self.ris.oggetto))
        os.makedirs(cart, exist_ok=True)
        percorso = os.path.join(cart, f"arcobaleno_{M.nome_cartella(self.ris.oggetto)}.mp4")
        self._inizio_lavoro("Creo il video (circa un minuto)…")
        grigio = self.v_grigio.get()

        def lavoro():
            try:
                p = M.crea_video(self.ris, percorso, grigio=grigio, avviso=lambda s: self.coda.put(("log", s)),
                                 annulla=self.annulla, progresso=lambda f: self.coda.put(("prog", f)))
                self.coda.put(("video", p))
            except M.Annullato:
                self.coda.put(("annullato", None))
            except Exception as e:
                self.coda.put(("errore", f"{e}\n{traceback.format_exc()}"))

        self.lavoro = threading.Thread(target=lavoro, daemon=True)
        self.lavoro.start()

    def apri(self):
        if self.cartella_oggetto:
            e = apri_cartella(self.cartella_oggetto)
            if e:
                self.scrivi("Non riesco ad aprire la cartella: " + e)

    def cambia_cartella(self):
        try:
            os.makedirs(self.cartella, exist_ok=True)
        except OSError:
            pass
        p = scegli_cartella(self.cartella, self.root)
        if p:
            self.cartella = p
            self.imp["cartella"] = p
            salva_impostazioni(self.imp)
            self._aggiorna_cartella()

    def _aggiorna_cartella(self):
        self.l_cartella.configure(text="Salva in: " + self.cartella.replace(os.path.expanduser("~"), "~"))

    def chiudi(self):
        self.annulla.set()
        try:
            self.imp["geometria"] = self.root.geometry()
        except Exception:
            pass
        salva_impostazioni(self.imp)
        self.root.destroy()


# =============================================================================
# Autotest
# =============================================================================
def fits_finto(a, ra=148.96969, dec=69.67938, scala_gradi=0.25 / 600):
    """FITS minimo BITPIX -32 (come quelli di SkyView), per provare la lettura."""
    n2, n1 = a.shape
    sch = [("SIMPLE", "T"), ("BITPIX", "-32"), ("NAXIS", "2"), ("NAXIS1", str(n1)), ("NAXIS2", str(n2)),
           ("CTYPE1", "'RA---TAN'"), ("CTYPE2", "'DEC--TAN'"), ("CRVAL1", repr(float(ra))),
           ("CRVAL2", repr(float(dec))), ("CRPIX1", repr(n1 / 2 + 0.5)), ("CRPIX2", repr(n2 / 2 + 0.5)),
           ("CDELT1", repr(-scala_gradi)), ("CDELT2", repr(scala_gradi))]
    righe = [f"{k:<8}= {v:>20}".ljust(80) for k, v in sch] + ["END".ljust(80)]
    h = "".join(righe)
    h += " " * (-len(h) % 2880)
    dati = np.asarray(a[::-1], ">f4").tobytes()
    dati += b"\0" * (-len(dati) % 2880)
    return h.encode("ascii") + dati


def autotest(con_rete=False):
    cartella_rapporto = os.getcwd()
    rapporto = os.path.join(cartella_rapporto, "autotest_arcobaleno.txt")
    righe = []
    esito = {"ok": True}

    def log(s):
        righe.append(s)
        print(s, flush=True)

    def verifica(cond, testo):
        log(("  OK    " if cond else "  ERRORE ") + testo)
        if not cond:
            esito["ok"] = False

    log(f"Arcobaleno {VERSIONE} – autotest {'con rete' if con_rete else 'senza rete'} – {time.strftime('%d/%m/%Y %H:%M')}")
    log(f"Python {sys.version.split()[0]}, numpy {np.__version__}, eseguibile: {getattr(sys, 'frozen', False)}")
    log(f"ffmpeg: {M.trova_ffmpeg() or 'non trovato (verrà creata una GIF)'}")
    tmp = tempfile.mkdtemp(prefix="arcobaleno_autotest_")
    ris = None
    try:
        if not con_rete:
            # 1) lettore FITS
            a = np.arange(12 * 10, dtype=np.float32).reshape(10, 12)
            b, h = M.leggi_fits(fits_finto(a))
            verifica(np.allclose(a, b) and abs(h["CRVAL2"] - 69.67938) < 1e-6, "lettura FITS (BITPIX -32, orientamento)")
            # 1b) nucleo saturo (buco interno) riempito, bordo senza dati lasciato tratteggiato
            yy, xx = np.mgrid[0:200, 0:200]
            g = 100 * np.exp(-((xx - 100) ** 2 + (yy - 100) ** 2) / 50.0) + np.random.default_rng(0).normal(0, .1, (200, 200))
            g[97:104, 97:104] = np.nan
            g[:, :10] = np.nan
            im, sc, inf = M.prepara_banda(g)
            verifica(inf["buchi_riempiti"] == 49 and im[100, 100] > 0.95 and not sc[100, 100] and sc[:, :10].all(),
                     "nucleo saturo riempito, bordo senza dati tratteggiato")
            # 2) scaricamento simulato: HTML d'errore, tempo scaduto, zona vuota, survey di riserva
            originale = M._scarica
            prova = M.dati_di_prova(pixel=300)
            immagini = {b.d["survey"][0][0]: b for b in prova.bande}

            def finto(url, tempo_max=0):
                if "FIRST" in url:
                    return fits_finto(np.zeros((300, 300)))
                if "NVSS" in url:
                    return fits_finto(np.random.default_rng(1).normal(0, 1, (300, 300)) +
                                      50 * np.exp(-((np.mgrid[0:300, 0:300] - 150) ** 2).sum(0) / 200))
                if "PSPC%200.6" in url:
                    raise TimeoutError("simulato: SkyView non risponde")
                if "PSPC%201.0" in url or "SwiftXRT" in url:
                    return b"<html><body>No data found for this position</body></html>"
                if "Near%20UV" in url or "Far%20UV" in url:
                    return fits_finto(np.zeros((300, 300)))
                for s, b in immagini.items():
                    if urllib_quote(s) in url and b.img is not None:
                        return fits_finto(b.img * 100)
                return fits_finto(np.random.default_rng(2).poisson(0.3, (300, 300)).astype(float))

            # 2a) dal nome alle coordinate: alias italiano, NED simulato, nome sconosciuto
            ned_orig = M._ned
            chiesti = []

            def ned_finto(nome):
                chiesti.append(nome)
                tab = {"Cassiopeia A": (350.85, 58.815, "Cassiopeia A"), "M 82": (148.96969, 69.67938, "MESSIER 082")}
                return tab.get(nome)

            M._ned = ned_finto
            M._scarica = finto
            msg = []
            try:
                pos, ra, dec, _ = M.risolvi_nome("Cassiopea A", avviso=msg.append)
                verifica(chiesti[0] == "Cassiopeia A" and abs(dec - 58.815) < 1e-6 and pos.startswith("350.85"),
                         "«Cassiopea A» tradotto in «Cassiopeia A» e trovato con NED")
                pos, ra, dec, _ = M.risolvi_nome("299.868, 40.734", avviso=msg.append)
                verifica(pos == "299.868, 40.734" and ra is None, "coordinate scritte a mano passate così come sono")
                try:
                    M._scarica = lambda url, tempo_max=0: b"<html>SkyView images <script>"
                    M.risolvi_nome("Oggetto Inesistente 123", avviso=msg.append)
                    verifica(False, "nome sconosciuto: doveva dare un errore chiaro")
                except M.NomeNonTrovato as e:
                    verifica("Prova il nome inglese" in str(e), "nome sconosciuto: messaggio chiaro, nessuna banda chiesta")
                # sovraccarico: DSS2 risponde «Too Many Processes» due volte, poi dà il FITS
                conta = {"dss": 0}

                def finto_occupato(url, tempo_max=0):
                    if "DSS2%20Red" in url and "Pixels=300" in url and conta["dss"] < 2:
                        conta["dss"] += 1
                        return b"Too Many Processes Too Many Processes: Sorry, our system is overloaded"
                    return finto(url, tempo_max)

                att = M.ATTESA_OCCUPATO
                M.ATTESA_OCCUPATO = 0.3
                M._scarica = finto_occupato
                ris = M.scarica_tutto("M 82", 15, 300, avviso=msg.append)
                M.ATTESA_OCCUPATO = att
                vis = [b for b in ris.bande if b.chiave == "visibile"][0]
                verifica(conta["dss"] == 2 and vis.survey == "DSS2 Red" and vis.presente,
                         "SkyView sovraccarico: aspetta e riprova la stessa survey (non passa alle altre)")
                # tutto sovraccarico per sempre → messaggio «riprova», poi «Riprova le mancanti»
                M._scarica = lambda url, tempo_max=0: b"Too Many Processes"
                M.ATTESA_OCCUPATO = 0.2
                tmax = M.TEMPO_MAX_TOTALE
                M.TEMPO_MAX_TOTALE = 8
                prova2 = M.Risultato("M 82", 15, 300)
                prova2.posizione = "148.97,69.68"
                M._scarica_bande(prova2, prova2.bande[:2], msg.append, None)
                M.TEMPO_MAX_TOTALE = tmax
                verifica(all(b.occupato and "sovraccarico" in b.messaggio for b in prova2.bande[:2]),
                         "SkyView sempre sovraccarico: le bande dicono «riprova più tardi», non «nessuna survey»")
                M._scarica = finto
                M.ATTESA_OCCUPATO = att
                M.scarica_mancanti(prova2, avviso=msg.append)
                verifica(prova2.bande[0].presente or prova2.bande[1].presente,
                         "«Riprova le mancanti» recupera le bande quando SkyView torna libero")
            finally:
                M._scarica = originale
                M._ned = ned_orig
            r = {b.chiave: b for b in ris.bande}
            verifica(r["radio"].survey == "NVSS", "radio: FIRST vuoto → ripiego su NVSS")
            verifica(r["x"].survey == "RASS-Cnt Broad", "raggi X: PSPC non risponde, PSPC e Swift rispondono HTML → RASS")
            verifica(r["uv"].survey == "UVOT UVW1 Intensity" and r["uv"].lunghezza == "0,26 µm",
                     "ultravioletto: GALEX vuoto → Swift UVOT, lunghezza d'onda aggiornata")
            verifica(len(ris.presenti) == 6, f"bande presenti: {len(ris.presenti)} su 6")
            verifica(abs(ris.dec - 69.67938) < 1e-4, "centro letto dall'intestazione")
            # 2b) «Alta risoluzione» con archivi simulati: un'osservazione Hubble che copre metà campo
            try:
                import alta_risoluzione as A
                base = M.dati_di_prova(pixel=240)
                g = A.Griglia.da_risultato(base)
                n = g.n
                xs = np.array([0, n / 2, n / 2, 0])
                ys = np.array([0, 0, n - 1, n - 1])
                ra_v, dec_v = g.pix2world(xs, ys)
                poli = "POLYGON ICRS " + " ".join(f"{a:.6f} {d:.6f}" for a, d in zip(ra_v, dec_v))
                rac, decc = g.pix2world(np.array([n / 4]), np.array([(n - 1) / 2]))
                righe_cone = [
                    dict(obsid="1", obs_collection="HST", dataproduct_type="image", intentType="science",
                         dataRights="PUBLIC", instrument_name="ACS/WFC", filters="F555W", em_min=500.0, em_max=600.0,
                         s_region=poli, calib_level=3, t_min=55000, t_exptime=1000, obs_id="j1"),
                    dict(obsid="2", obs_collection="JWST", dataproduct_type="image", intentType="science",
                         dataRights="PUBLIC", instrument_name="NIRSPEC", filters="F100LP", em_min=1000.0, em_max=2000.0,
                         s_region=poli, calib_level=3, t_min=59000, t_exptime=100, obs_id="n1")]
                prodotti = [dict(productFilename="j1_wht.fits", dataURI="mast:HST/product/j1_wht.fits", size=9,
                                 productType="SCIENCE", calib_level=3),
                            dict(productFilename="j1_drz.fits", dataURI="mast:HST/product/j1_drz.fits", size=1234567,
                                 productType="SCIENCE", calib_level=3)]
                orig = (A.mast, A.interroga_heasarc, A.scarica_file)
                A.mast = lambda serv, par, annulla=None, pagine=0: righe_cone if serv == "Mast.Caom.Cone" else prodotti
                A.interroga_heasarc = lambda q, annulla=None: []
                scala = base.pixel_arcsec / 2 / 3600
                nn = n                                   # metà larghezza, a pixel dimezzati
                yy, xx = np.mgrid[0:2 * nn, 0:nn]
                gal = 50 * np.exp(-(((xx - nn) / 30.0) ** 2 + ((yy - nn) / 12.0) ** 2)) + 1.0

                def scarica_finto(url, dest, *a, **k):
                    with open(dest, "wb") as f:
                        f.write(fits_finto(gal[::-1], ra=float(rac[0]), dec=float(decc[0]), scala_gradi=scala))
                A.scarica_file = scarica_finto
                try:
                    per_banda = A.cerca_candidati(base, avviso=msg.append)
                    vis = per_banda.get("visibile", [])
                    verifica(len(vis) == 1 and vis[0]["nome_file"] == "j1_drz.fits" and vis[0]["dimensione"] == 1234567
                             and 0.4 < (vis[0]["copertura"] or 0) < 0.6 and "ir_vicino" not in per_banda,
                             "alta risoluzione: Hubble trovato (file drz, dimensione, copre metà campo), NIRSpec escluso")
                    A.applica(base, vis, avviso=msg.append)
                    bv = [b for b in base.bande if b.chiave == "visibile"][0]
                    verifica(bool(bv.alta) and bv.etichetta.startswith("Hubble F555W") and bv.impronta is not None
                             and 0.4 < bv.impronta.mean() < 0.6 and bv.img is not None,
                             "alta risoluzione: riproiettato sulla griglia, metà campo, resto da SkyView")
                    cart_a = os.path.join(tmp, "alta")
                    M.salva_immagini(base, cart_a, avviso=msg.append)
                    sh_a = open(os.path.join(cart_a, "scarica_fits.sh"), encoding="utf-8").read()
                    verifica("mast.stsci.edu/api/v0.1/Download/file?uri=mast:HST/product/j1_drz.fits" in sh_a,
                             "alta risoluzione: il .sh scarica il file originale di MAST")
                    verifica(A.torna_a_skyview(base) == 1 and not bv.alta and bv.etichetta.endswith("(prova)"),
                             "«Torna a SkyView» rimette la banda di SkyView")
                finally:
                    A.mast, A.interroga_heasarc, A.scarica_file = orig
            except ImportError as e:
                verifica(False, f"alta risoluzione: manca {e}")
            # 3) salvataggi con dati di prova (una banda mancante, una zona non coperta)
            ris = M.dati_di_prova(pixel=400)
        else:
            for nome, ra0, dec0 in (("Cassiopea A", 350.85, 58.81), ("Cygnus A", 299.868, 40.734)):
                try:
                    _, ra, dec, descr = M.risolvi_nome(nome, avviso=log)
                    verifica(abs(ra - ra0) < 0.1 and abs(dec - dec0) < 0.1, f"«{nome}» → {descr}")
                except Exception as e:
                    verifica(False, f"«{nome}»: {e}")
            log("Scarico M 82 da SkyView (campo 15′, 600 pixel)…")
            t0 = time.time()
            ris = M.scarica_tutto("M 82", 15, 600, avviso=log)
            log(f"  tempo: {time.time() - t0:.0f} s")
            for b in ris.bande:
                log(f"  {b.nome:18s} {b.survey or '-':20s} {b.messaggio}")
            verifica(len(ris.presenti) >= 4, f"almeno 4 bande scaricate ({len(ris.presenti)})")
            try:
                import alta_risoluzione as A
                t1 = time.time()
                per_banda = A.cerca_candidati(ris, avviso=log)
                for k, lista in per_banda.items():
                    for c in lista[:3]:
                        log(f"    {k:10s} {c['telescopio']:10s} {c['strumento'][:14]:14s} {c['filtro'][:12]:12s} "
                            f"copre {0 if c['copertura'] is None else c['copertura'] * 100:3.0f}%  "
                            f"{A.formatta_dimensione(c['dimensione']):>8s}  {c['nome_file'][:50]}")
                verifica(len(per_banda) >= 2, f"alta risoluzione: file trovati in {len(per_banda)} bande "
                                              f"({time.time() - t1:.0f} s)")
                chandra = [c for c in per_banda.get("x", []) if c["tipo"] == "chandra"][:1]
                if chandra:
                    A.applica(ris, chandra, avviso=log)
                    bx = [b for b in ris.bande if b.chiave == "x"][0]
                    verifica(bool(bx.alta), "alta risoluzione: Chandra scaricato, riproiettato e usato")
            except Exception as e:
                verifica(False, f"alta risoluzione: {e}\n{traceback.format_exc()}")
        cart = os.path.join(tmp, M.nome_cartella(ris.oggetto)) if not con_rete else \
            os.path.join(M.cartella_predefinita(), M.nome_cartella(ris.oggetto) + "_autotest")
        file = M.salva_immagini(ris, cart, avviso=log)
        verifica(all(os.path.getsize(f) > 500 for f in file), f"{len(file)} file salvati in {cart}")
        sh = open(os.path.join(cart, "scarica_fits.sh"), encoding="utf-8").read()
        verifica(sh.startswith("#!/bin/bash") and "skyview.gsfc.nasa.gov" in sh and "${PIXEL}" in sh,
                 "file scarica_fits.sh")
        t0 = time.time()
        v = M.crea_video(ris, os.path.join(cart, "arcobaleno_prova.mp4"), lato=720, avviso=log)
        verifica(os.path.getsize(v) > 10000, f"video {os.path.basename(v)} ({os.path.getsize(v) / 1e6:.1f} MB, {time.time() - t0:.0f} s)")
    except Exception as e:
        verifica(False, f"eccezione: {e}\n{traceback.format_exc()}")

    # 4) finestra vera
    try:
        import tkinter as tk
        root = tk.Tk(className=CLASSE)
        app = App(root)
        log(f"  classe della finestra: {root.winfo_class()} (StartupWMClass=Arcobaleno)")
        passi = []

        def fase(n=0):
            try:
                if n == 0 and ris is not None:
                    ris.cartella = cart
                    app.mostra(ris)
                elif n == 1:
                    app.v_t.set(1.5)
                    app.richiedi_ridisegno()
                elif n == 2:
                    app.v_vista.set("arcobaleno")
                    app.richiedi_ridisegno()
                elif n == 3:
                    app.v_vista.set("tre_mondi")
                    app.richiedi_ridisegno()
                elif n == 4:
                    app.v_testo.set("200 %")
                    app.imposta_testo()
                    app.v_vista.set("bande")
                    app.riproduci()
                elif n == 5:
                    import alta_risoluzione as A
                    c = A._candidato(banda="visibile", telescopio="Hubble", strumento="ACS/WFC", filtro="F555W",
                                     lunghezza="0,55 µm", copertura=0.5, dimensione=1234567, data="2010-01-01",
                                     scelto=True, nome_file="j1_drz.fits", url="https://esempio/j1_drz.fits")
                    app._dialogo_alta({"visibile": [c]})
                    passi.append(5 if getattr(app, "_dialogo", None) is not None else "errore: niente dialogo")
                    app._dialogo.destroy()
                elif n == 6:
                    passi.append(app.foto is not None)
                    app.v_testo.set(app.imp.get("testo_prima", "150 %"))
                    app.imposta_testo()
                    root.destroy()
                    return
                passi.append(n)
                root.after(900, fase, n + 1)
            except Exception as e:
                passi.append(f"errore: {e}\n{traceback.format_exc()}")
                root.destroy()

        app.imp["testo_prima"] = app.v_testo.get()
        root.after(500, fase)
        root.mainloop()
        errori = [p for p in passi if isinstance(p, str)]
        verifica(not errori and passi and passi[-1] is True,
                 "finestra: cursore, falsi colori, tre mondi, testo 200 %, sfoglia, tabella alta risoluzione"
                 + (f" – {errori}" if errori else ""))
    except Exception as e:
        verifica(False, f"finestra: {e}\n{traceback.format_exc()}")

    log("ESITO: " + ("TUTTO OK" if esito["ok"] else "CI SONO ERRORI"))
    with open(rapporto, "w", encoding="utf-8") as f:
        f.write("\n".join(righe) + "\n")
    print(f"Rapporto scritto in {rapporto}")
    if not con_rete:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if esito["ok"] else 1


def urllib_quote(s):
    import urllib.parse
    return urllib.parse.quote(s)


def main():
    if "--autotest" in sys.argv:
        sys.exit(autotest(False))
    if "--autotest-rete" in sys.argv:
        sys.exit(autotest(True))
    import tkinter as tk
    root = tk.Tk(className=CLASSE)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
