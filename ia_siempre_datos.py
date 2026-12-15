#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IA Siempre Datos
================
IA con memoria propia que aprende sola:

  1. Busca la respuesta en su base de conocimiento local (SQLite + FTS5).
  2. Si no sabe, scrapea internet (Wikipedia + DuckDuckGo), guarda lo que
     encuentra y vuelve a buscar.
  3. Si aun así no sabe, le pregunta a la API de Gemini, y GUARDA la
     respuesta: la próxima vez ya la sabe ("Gemini le enseña").
  4. Opcional: aprendizaje automático en segundo plano (re-scrapea temas
     cada cierto tiempo para mantener los datos frescos).

Instalación:
    pip install requests beautifulsoup4

Uso:
    python ia_siempre_datos.py            # interfaz gráfica (Tkinter)
    python ia_siempre_datos.py --cli      # consola (sirve en Colab/servidores)
    python ia_siempre_datos.py --cli --auto   # consola + aprendizaje en segundo plano

API key de Gemini (gratis en https://aistudio.google.com/apikey):
    - variable de entorno GEMINI_API_KEY, o
    - campo "gemini_api_key" en config.json, o
    - botón "API key" en la interfaz.
"""
import argparse
import hashlib
import ipaddress
import json
import os
import queue
import random
import re
import socket
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from urllib import robotparser
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from bs4 import BeautifulSoup

BASE = os.path.dirname(os.path.abspath(__file__))
# En un servidor con disco persistente, apunta DATA_DIR ahí para no perder lo aprendido.
DATA_DIR = os.environ.get("DATA_DIR", BASE)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "conocimiento.db")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
UA = "Mozilla/5.0 (compatible; IASiempreDatos/1.0; uso personal)"

CONFIG_DEFECTO = {
    "gemini_api_key": "",
    "gemini_model": "gemini-2.5-flash",
    "idioma_wiki": "es",
    "paginas_por_busqueda": 4,
    "umbral_confianza": 0.6,       # 0-1: qué tan completa debe ser la coincidencia local
    "refrescar_pagina_horas": 24,  # no re-scrapear la misma URL antes de esto
    "intervalo_auto_min": 30,      # aprendizaje en segundo plano
    "temas_auto": [
        "inteligencia artificial", "noticias de tecnología", "historia de México",
        "ciencia espacial", "videojuegos retro", "Nintendo Wii", "programación en Python",
    ],
}

STOP = set("""
el la los las un una unos unas de del al y o u en por para con sin sobre que es son fue ser como cual
cuales quien quienes cuando donde cuanto cuantos cuanta cuantas me te se su sus mi tu lo le les ya mas
muy pero si no hay esta este esto estos estas eso esa ese cuentame dime explica explicame dame
the a an of is are was were what who when where how why which to in on and or for with from by about tell me
eres soy somos puedes puede podrias haces hacer hago quiero quieres saber sabes conoces favor hola gracias algo cosa cosas
tengo tienes tiene tienen hablame habla busca buscar dime you your do does can please hello hi
""".split())
SHORT_OK = {"ia", "ai", "pc", "tv", "os", "ps", "js", "ui", "ux", "db", "ip"}


# --------------------------------------------------------------------------- utilidades
def cargar_config():
    cfg = dict(CONFIG_DEFECTO)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    else:
        guardar_config(cfg)
    if os.environ.get("GEMINI_API_KEY"):
        cfg["gemini_api_key"] = os.environ["GEMINI_API_KEY"]
    return cfg


def guardar_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def normalizar(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.lower()


def palabras_clave(texto):
    toks = re.findall(r"[a-z0-9]+", normalizar(texto))
    vistos, out = set(), []
    for t in toks:
        if t in STOP or (len(t) < 3 and t not in SHORT_OK and not any(c.isdigit() for c in t)):
            continue
        if t not in vistos:
            vistos.add(t)
            out.append(t)
    return out


def ahora():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- base de conocimiento
class Conocimiento:
    def __init__(self, path=DB_PATH):
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.con.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
                    texto, titulo, url UNINDEXED, origen UNINDEXED, fecha UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2');
                CREATE TABLE IF NOT EXISTS vistos(hash TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS paginas(url TEXT PRIMARY KEY, fecha TEXT);
            """)
            self.con.commit()

    def agregar(self, texto, titulo, url, origen):
        h = hashlib.sha1(texto.encode("utf-8")).hexdigest()
        with self.lock:
            cur = self.con.execute("INSERT OR IGNORE INTO vistos(hash) VALUES (?)", (h,))
            if cur.rowcount == 0:
                return False
            self.con.execute(
                "INSERT INTO chunks(texto,titulo,url,origen,fecha) VALUES (?,?,?,?,?)",
                (texto, titulo, url, origen, ahora()))
            self.con.commit()
            return True

    def pagina_reciente(self, url, horas):
        with self.lock:
            r = self.con.execute("SELECT fecha FROM paginas WHERE url=?", (url,)).fetchone()
        if not r:
            return False
        try:
            return datetime.now() - datetime.strptime(r[0], "%Y-%m-%d %H:%M:%S") < timedelta(hours=horas)
        except Exception:
            return False

    def marcar_pagina(self, url):
        with self.lock:
            self.con.execute("INSERT OR REPLACE INTO paginas(url,fecha) VALUES (?,?)", (url, ahora()))
            self.con.commit()

    def buscar(self, pregunta, limite=10):
        kws = palabras_clave(pregunta)
        if not kws:
            return [], kws
        consulta = " OR ".join(f'"{k}"' for k in kws)
        try:
            with self.lock:
                filas = self.con.execute(
                    "SELECT texto,titulo,url,origen,bm25(chunks) FROM chunks "
                    "WHERE chunks MATCH ? ORDER BY bm25(chunks) LIMIT ?",
                    (consulta, limite)).fetchall()
        except sqlite3.OperationalError:
            return [], kws
        res = []
        for texto, titulo, url, origen, score in filas:
            toks = set(re.findall(r"[a-z0-9]+", normalizar(texto)))
            ttoks = set(re.findall(r"[a-z0-9]+", normalizar((titulo or "") + " " + (url or ""))))
            hits = sum(1 for k in kws if k in toks)
            res.append({"texto": texto, "titulo": titulo, "url": url, "origen": origen,
                        "bm25": score, "cobertura": hits / len(kws), "hits": hits,
                        "titulo_hit": any(k in ttoks for k in kws)})
        # mejor cobertura; luego palabra en el título; luego lo enseñado (gemini/manual); luego bm25
        res.sort(key=lambda r: (-r["cobertura"],
                                0 if r["titulo_hit"] else 1,
                                0 if r["origen"] in ("gemini", "manual") else 1,
                                r["bm25"]))
        return res, kws

    def vaciar_web(self):
        """Borra lo scrapeado de la web (conserva lo enseñado por Gemini y por ti)."""
        with self.lock:
            filas = self.con.execute("SELECT texto FROM chunks WHERE origen='web'").fetchall()
            for (t,) in filas:
                self.con.execute("DELETE FROM vistos WHERE hash=?", (hashlib.sha1(t.encode("utf-8")).hexdigest(),))
            self.con.execute("DELETE FROM chunks WHERE origen='web'")
            self.con.execute("DELETE FROM paginas")
            self.con.commit()
        return len(filas)

    def stats(self):
        with self.lock:
            filas = self.con.execute("SELECT origen, COUNT(*) FROM chunks GROUP BY origen").fetchall()
        d = {o: n for o, n in filas}
        d["total"] = sum(d.values())
        return d


# --------------------------------------------------------------------------- scraper
class Rastreador:
    def __init__(self, kb, cfg, log=print):
        self.kb, self.cfg, self.log = kb, cfg, log
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "es,en;q=0.8"})
        self._robots = {}

    @staticmethod
    def _es_publica(url):
        """Evita que el scraper toque redes internas (localhost, 192.168.x.x, etc.)."""
        try:
            host = urlparse(url).hostname
            for info in socket.getaddrinfo(host, None):
                ip = ipaddress.ip_address(info[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    return False
            return True
        except Exception:
            return False

    def _permitido(self, url):
        if not self._es_publica(url):
            return False
        p = urlparse(url)
        host = f"{p.scheme}://{p.netloc}"
        if host not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.s.get(host + "/robots.txt", timeout=6)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except Exception:
                rp.parse([])
            self._robots[host] = rp
        try:
            return self._robots[host].can_fetch(UA, url)
        except Exception:
            return True

    def buscar_urls(self, consulta, n):
        urls = []
        lang = self.cfg.get("idioma_wiki", "es")
        try:  # Wikipedia (API oficial, muy fiable)
            r = self.s.get(f"https://{lang}.wikipedia.org/w/api.php", timeout=10, params={
                "action": "query", "list": "search", "srsearch": consulta,
                "format": "json", "srlimit": 2, "utf8": 1})
            for it in r.json().get("query", {}).get("search", []):
                t = it["title"]
                urls.append((t, f"https://{lang}.wikipedia.org/wiki/{quote(t.replace(' ', '_'))}"))
        except Exception as e:
            self.log(f"[web] Wikipedia falló: {e}")
        try:  # DuckDuckGo (versión HTML)
            r = self.s.post("https://html.duckduckgo.com/html/", data={"q": consulta}, timeout=10)
            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.select("a.result__a"):
                href = a.get("href", "")
                if "uddg=" in href:
                    href = unquote(parse_qs(urlparse(href).query).get("uddg", [""])[0])
                elif href.startswith("//"):
                    href = "https:" + href
                if href.startswith("http"):
                    urls.append((a.get_text(" ", strip=True), href))
        except Exception as e:
            self.log(f"[web] DuckDuckGo falló: {e}")
        vistos, out = set(), []
        for t, u in urls:
            if u not in vistos:
                vistos.add(u)
                out.append((t, u))
        return out[:n]

    def extraer(self, url):
        if not self._permitido(url):
            self.log(f"[web] robots.txt no permite: {url}")
            return None, []
        r = self.s.get(url, timeout=12)
        if "html" not in r.headers.get("Content-Type", ""):
            return None, []
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "noscript"]):
            tag.decompose()
        titulo = soup.title.get_text(" ", strip=True) if soup.title else url
        partes = []
        for el in soup.find_all(["p", "li"]):
            t = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            t = re.sub(r"\[\d+\]", "", t)
            if len(t) >= 50:
                partes.append(t)
        chunks, actual = [], ""
        for p in partes:
            if len(actual) + len(p) > 700 and actual:
                chunks.append(actual)
                actual = ""
            actual = (actual + " " + p).strip()
        if actual:
            chunks.append(actual)
        return titulo, chunks[:40]

    def aprender(self, consulta, max_paginas=None):
        """Scrapea la web sobre `consulta` y guarda. Devuelve cuántos fragmentos nuevos."""
        nuevos = 0
        n = int(max_paginas or self.cfg.get("paginas_por_busqueda", 4))
        horas = self.cfg.get("refrescar_pagina_horas", 24)
        for titulo, url in self.buscar_urls(consulta, n):
            if self.kb.pagina_reciente(url, horas):
                continue
            try:
                self.log(f"[web] leyendo {url}")
                t, chunks = self.extraer(url)
                for c in chunks:
                    if self.kb.agregar(c, t or titulo, url, "web"):
                        nuevos += 1
                if t is not None:
                    self.kb.marcar_pagina(url)
            except Exception as e:
                self.log(f"[web] error en {url}: {e}")
            time.sleep(0.8)  # cortesía
        self.log(f"[web] '{consulta}': {nuevos} fragmentos nuevos")
        return nuevos


# --------------------------------------------------------------------------- Gemini
SISTEMA_CODIGO = (
    "Eres un asistente experto en programación. Responde en el idioma de la pregunta. Entrega código completo, "
    "correcto y listo para ejecutar dentro de un bloque ```lenguaje```, con comentarios breves, y después una "
    "explicación de máximo 5 líneas. No inventes funciones ni librerías que no existan. Si falta información, "
    "asume lo más razonable y dilo en una línea.")


def preguntar_gemini(pregunta, cfg, sistema=None):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        raise RuntimeError("No hay API key de Gemini (variable GEMINI_API_KEY, config.json o botón 'API key').")
    modelo = cfg.get("gemini_model", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
    cuerpo = {
        "systemInstruction": {"parts": [{"text": sistema or
            "Eres el maestro de una IA que está aprendiendo. Responde en el idioma de la pregunta, "
            "de forma clara, factual y concisa (máximo 6 oraciones). Si no estás seguro, dilo."}]},
        "contents": [{"role": "user", "parts": [{"text": pregunta}]}],
    }
    ultimo = None
    for intento in range(3):
        r = requests.post(url, json=cuerpo, timeout=60,
                          headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        if r.status_code in (429, 500, 503):
            ultimo = f"HTTP {r.status_code}"
            time.sleep(2 * (intento + 1))
            continue
        if r.status_code != 200:
            raise RuntimeError(f"Gemini respondió {r.status_code}: {r.text[:200]}")
        data = r.json()
        try:
            partes = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in partes).strip()
        except (KeyError, IndexError):
            raise RuntimeError(f"Respuesta inesperada de Gemini: {str(data)[:200]}")
    raise RuntimeError(f"Gemini no disponible ({ultimo}). Intenta en un momento.")


# --------------------------------------------------------------------------- cerebro
class Cerebro:
    def __init__(self, log=print):
        self.cfg = cargar_config()
        self.log = log
        self.kb = Conocimiento()
        self.rastreador = Rastreador(self.kb, self.cfg, log)
        self.nombre = os.environ.get("NOMBRE_IA", "BitAI")

    def _integrada(self, pregunta):
        """Charla básica que NO debe buscarse en internet."""
        n = re.sub(r"\s+", " ", normalizar(pregunta).strip(" ¿?¡!.,;:"))
        if len(n) < 30 and re.match(r"^(hola|holi|buenas|hey|buenos dias|buenas tardes|buenas noches|que tal|saludos)\b", n):
            return f"¡Hola! Soy {self.nombre}. Pregúntame lo que quieras: si no lo sé, lo busco en internet."
        if re.search(r"\b(que|quien) (eres|sos)\b|como te llamas|cual es tu nombre|presentate|who are you|what are you", n):
            return (f"Soy {self.nombre}, una IA que aprende sola. Guardo lo que sé en mi memoria; si no lo sé, "
                    "lo busco en internet y, si sigo sin saberlo, le pregunto a Gemini y lo aprendo para la próxima vez.")
        if re.search(r"que (puedes|sabes) hacer|para que sirves|como funcionas|en que me puedes ayudar|que haces", n):
            return ("Puedo responder preguntas sobre muchos temas. Busco primero en lo que ya aprendí, luego en internet, "
                    "y si aun así no lo sé, Gemini me enseña. Prueba con algo concreto, por ejemplo: «¿Qué es la Nintendo Wii?»")
        if re.search(r"quien te (creo|hizo|programo|desarrollo)|quien es tu (creador|dueno)", n):
            return "Soy un proyecto hecho en Python con memoria propia; mi administrador me va enseñando cosas nuevas."
        if len(n) < 25 and re.match(r"^(gracias|muchas gracias|ok|vale|listo|perfecto|genial)\b", n):
            return "¡De nada! Aquí sigo por si tienes otra pregunta."
        return None

    _VERBOS_CODIGO = (r"\b(escribe|escribeme|genera|generame|crea|creame|haz|hazme|dame|programa|programame|"
                      r"implementa|codifica|necesito|quiero|ayudame|como (hago|puedo|se hace)|write|create|make|"
                      r"generate|how (do i|to))\b")
    _TEMAS_CODIGO = (r"(codigo|script|funcion|programa|algoritmo|snippet|bucle|consulta sql|query|endpoint|"
                     r"regex|expresion regular|api rest|en python|en javascript|en js|en c#|en csharp|en c\+\+|"
                     r"en java|en php|en sql|en html|en css|en rust|en go|en bash|en typescript|in python|"
                     r"in javascript|in c#)")

    def _es_pedido_codigo(self, pregunta):
        n = normalizar(pregunta)
        return bool(re.search(self._VERBOS_CODIGO, n)) and bool(re.search(self._TEMAS_CODIGO, n))

    def generar_codigo(self, pregunta):
        """Gemini escribe el código usando como referencia lo que BitAI ya aprendió de páginas de programación."""
        res, _ = self.kb.buscar(pregunta, limite=12)
        refs = [f"[{r['titulo']}] {r['texto'][:900]}" for r in res
                if r["origen"] in ("codigo", "docs") and (r["cobertura"] >= 0.3 or r["titulo_hit"])][:4]
        prompt = pregunta
        if refs:
            prompt += ("\n\nReferencias de mi base de conocimiento (úsalas solo si ayudan):\n"
                       + "\n---\n".join(refs))
        return preguntar_gemini(prompt, self.cfg, sistema=SISTEMA_CODIGO)

    def set_api_key(self, key):
        self.cfg["gemini_api_key"] = key.strip()
        guardar_config(self.cfg)

    def ensenar(self, pregunta, respuesta):
        return self.kb.agregar(f"Pregunta: {pregunta}\nRespuesta: {respuesta}",
                               pregunta, "", "manual")

    def _confiable(self, res):
        if not res:
            return False
        r = res[0]
        # una coincidencia suelta en medio de un texto cualquiera NO cuenta como saber algo
        return r["cobertura"] >= self.cfg.get("umbral_confianza", 0.6) and (r["hits"] >= 2 or r["titulo_hit"])

    def _componer(self, res, kws):
        mejor = res[0]
        if mejor["origen"] in ("gemini", "manual"):
            m = re.search(r"Respuesta:\s*(.*)", mejor["texto"], re.S)
            return (m.group(1).strip() if m else mejor["texto"]), f"memoria ({mejor['origen']})"
        if mejor["origen"] == "codigo":
            fuente = f"\n\nFuente: {mejor['url']}" if mejor.get("url") else ""
            return mejor["texto"][:2500] + fuente, "memoria (código)"
        etq = "Wikipedia (guardada)" if mejor["origen"] == "wiki" else "web (guardada)"
        frases = []
        for r in res[:3]:
            if r["origen"] not in ("web", "wiki", "docs"):
                continue
            for f in re.split(r"(?<=[.!?])\s+", r["texto"]):
                toks = set(re.findall(r"[a-z0-9]+", normalizar(f)))
                sc = sum(1 for k in kws if k in toks)
                if sc and len(f) > 30:
                    frases.append((sc, f.strip(), r["url"]))
        frases.sort(key=lambda x: -x[0])
        elegidas, vistas = [], set()
        for sc, f, u in frases:
            if f not in vistas and len(elegidas) < 3:
                vistas.add(f)
                elegidas.append((f, u))
        if not elegidas:
            return mejor["texto"][:500], etq
        fuentes = []
        for _, u in elegidas:
            if u not in fuentes:
                fuentes.append(u)
        texto = " ".join(f for f, _ in elegidas) + "\n\nFuentes: " + ", ".join(fuentes)
        extra = next((r for r in res if r["origen"] == "codigo" and r["url"] in fuentes), None)
        if extra:  # si la misma página tiene un ejemplo de código, se adjunta
            texto += "\n\nEjemplo de código:\n" + extra["texto"][:1500]
        return texto, etq

    def responder(self, pregunta, permitir_web=True, permitir_gemini=True):
        """Devuelve (respuesta, origen)."""
        charla = self._integrada(pregunta)
        if charla:
            return charla, "integrado"
        if not palabras_clave(pregunta):
            return ("No entendí bien tu pregunta. ¿Puedes ser más específico? "
                    "Por ejemplo: «¿Qué es la Nintendo Wii?»"), "sin búsqueda"
        if self._es_pedido_codigo(pregunta):
            if not permitir_gemini:
                return "La generación de código está desactivada por ahora.", "desactivado"
            try:
                return self.generar_codigo(pregunta), "Gemini (código)"
            except Exception as e:
                return f"No pude generar el código: {e}", "error"
        # 1) memoria local
        res, kws = self.kb.buscar(pregunta)
        if self._confiable(res):
            return self._componer(res, kws)
        # 2) scrapear internet
        if permitir_web:
            self.log("[ia] No lo sé del todo. Buscando en internet...")
            self.rastreador.aprender(pregunta)
            res, kws = self.kb.buscar(pregunta)
            if self._confiable(res):
                return self._componer(res, kws)
        # 3) Gemini enseña
        if not permitir_gemini:
            if res:
                txt, _ = self._componer(res, kws)
                return txt, "web (parcial)"
            return "Todavía no sé eso. Pronto estaré aprendiéndolo.", "desconocido"
        self.log("[ia] Sigo sin saberlo. Preguntándole a Gemini...")
        try:
            resp = preguntar_gemini(pregunta, self.cfg)
        except Exception as e:
            if res:  # algo parcial es mejor que nada
                txt, _ = self._componer(res, kws)
                return txt + f"\n\n(Respuesta parcial; Gemini no disponible: {e})", "web (parcial)"
            return f"No sé la respuesta y no pude consultar a Gemini: {e}", "error"
        if resp:
            self.kb.agregar(f"Pregunta: {pregunta}\nRespuesta: {resp}", pregunta, "", "gemini")
            return resp, "Gemini (aprendido)"
        return "No obtuve respuesta.", "error"


class AutoAprendizaje(threading.Thread):
    """Re-scrapea temas cada cierto tiempo para que los datos siempre estén frescos."""
    def __init__(self, cerebro):
        super().__init__(daemon=True)
        self.c = cerebro
        self.parar = threading.Event()

    def run(self):
        while not self.parar.is_set():
            temas = self.c.cfg.get("temas_auto") or []
            if temas:
                tema = random.choice(temas)
                self.c.log(f"[auto] aprendiendo sobre: {tema}")
                try:
                    self.c.rastreador.aprender(tema)
                except Exception as e:
                    self.c.log(f"[auto] error: {e}")
            self.parar.wait(max(1, int(self.c.cfg.get("intervalo_auto_min", 30))) * 60)


# --------------------------------------------------------------------------- interfaz gráfica
def lanzar_gui(auto=False):
    import tkinter as tk
    from tkinter import scrolledtext, simpledialog, messagebox

    cola = queue.Queue()
    cerebro = Cerebro(log=lambda m: cola.put(("log", m)))
    estado = {"auto": None}

    root = tk.Tk()
    root.title("BitAI")
    root.geometry("860x640")

    chat = scrolledtext.ScrolledText(root, wrap="word", state="disabled", font=("Segoe UI", 10))
    chat.pack(fill="both", expand=True, padx=8, pady=(8, 4))
    chat.tag_config("tu", foreground="#0b5cad", font=("Segoe UI", 10, "bold"))
    chat.tag_config("ia", foreground="#111111")
    chat.tag_config("origen", foreground="#777777", font=("Segoe UI", 8, "italic"))
    chat.tag_config("log", foreground="#999999", font=("Consolas", 8))

    def escribir(texto, tag):
        chat.config(state="normal")
        chat.insert("end", texto + "\n", tag)
        chat.see("end")
        chat.config(state="disabled")

    barra = tk.Label(root, anchor="w", fg="#555")
    barra.pack(fill="x", padx=8)

    def refrescar_stats():
        s = cerebro.kb.stats()
        barra.config(text=f"Conocimiento: {s.get('total', 0)} fragmentos  |  web: {s.get('web', 0)}  |  "
                          f"Gemini: {s.get('gemini', 0)}  |  manual: {s.get('manual', 0)}  |  "
                          f"auto-aprendizaje: {'ON' if estado['auto'] else 'OFF'}")

    marco = tk.Frame(root)
    marco.pack(fill="x", padx=8, pady=6)
    entrada = tk.Entry(marco, font=("Segoe UI", 11))
    entrada.pack(side="left", fill="x", expand=True, ipady=4)
    entrada.focus()

    def en_hilo(fn):
        threading.Thread(target=fn, daemon=True).start()

    def enviar(_=None):
        p = entrada.get().strip()
        if not p:
            return
        entrada.delete(0, "end")
        escribir("Tú: " + p, "tu")

        def trabajo():
            try:
                r, o = cerebro.responder(p)
                cola.put(("ia", r, o))
            except Exception as e:
                cola.put(("ia", f"Error: {e}", "error"))
        en_hilo(trabajo)

    def aprender_tema():
        t = simpledialog.askstring("Aprender tema", "¿Sobre qué tema quieres que investigue en internet?")
        if t:
            en_hilo(lambda: cerebro.rastreador.aprender(t))

    def ensenar():
        p = simpledialog.askstring("Enseñarle", "Pregunta:")
        if not p:
            return
        r = simpledialog.askstring("Enseñarle", "Respuesta correcta:")
        if r:
            cerebro.ensenar(p, r)
            escribir("[manual] aprendido ✔", "log")
            refrescar_stats()

    def api_key():
        k = simpledialog.askstring("API key de Gemini", "Pega tu API key (aistudio.google.com/apikey):", show="*")
        if k:
            cerebro.set_api_key(k)
            messagebox.showinfo("Listo", "API key guardada en config.json")

    def alternar_auto():
        if estado["auto"]:
            estado["auto"].parar.set()
            estado["auto"] = None
        else:
            estado["auto"] = AutoAprendizaje(cerebro)
            estado["auto"].start()
        refrescar_stats()

    for texto, cmd in [("Enviar", enviar), ("Aprender tema", aprender_tema), ("Enseñarle", ensenar),
                       ("Auto-aprendizaje", alternar_auto), ("API key", api_key)]:
        tk.Button(marco, text=texto, command=cmd).pack(side="left", padx=(6, 0))
    entrada.bind("<Return>", enviar)

    def sondear():
        try:
            while True:
                m = cola.get_nowait()
                if m[0] == "log":
                    escribir(m[1], "log")
                else:
                    escribir("IA: " + m[1], "ia")
                    escribir(f"   ↳ origen: {m[2]}", "origen")
                refrescar_stats()
        except queue.Empty:
            pass
        root.after(150, sondear)

    escribir("IA Siempre Datos lista. Pregúntame lo que sea: si no lo sé, lo busco en internet; "
             "y si sigo sin saberlo, le pregunto a Gemini y lo aprendo.", "origen")
    if not cerebro.cfg.get("gemini_api_key"):
        escribir("⚠ Falta la API key de Gemini (botón 'API key'). Sin ella solo uso memoria e internet.", "log")
    if auto:
        alternar_auto()
    refrescar_stats()
    sondear()
    root.mainloop()


# --------------------------------------------------------------------------- consola
def lanzar_cli(auto=False):
    cerebro = Cerebro()
    if auto:
        AutoAprendizaje(cerebro).start()
    print("IA Siempre Datos (consola). Comandos: /aprender <tema>  /ensenar  /stats  /salir")
    if not cerebro.cfg.get("gemini_api_key"):
        print("⚠ Falta GEMINI_API_KEY: solo usaré memoria e internet.")
    while True:
        try:
            p = input("\nTú: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not p:
            continue
        if p == "/salir":
            break
        if p == "/stats":
            print(cerebro.kb.stats())
        elif p.startswith("/aprender "):
            cerebro.rastreador.aprender(p[10:].strip())
        elif p == "/ensenar":
            q = input("Pregunta: ").strip()
            a = input("Respuesta: ").strip()
            if q and a:
                cerebro.ensenar(q, a)
                print("Aprendido ✔")
        else:
            r, o = cerebro.responder(p)
            print(f"\nIA: {r}\n   ↳ origen: {o}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="IA que aprende de internet y de Gemini")
    ap.add_argument("--cli", action="store_true", help="modo consola")
    ap.add_argument("--auto", action="store_true", help="activar auto-aprendizaje en segundo plano")
    a = ap.parse_args()
    if a.cli:
        lanzar_cli(a.auto)
    else:
        try:
            lanzar_gui(a.auto)
        except Exception as e:  # sin entorno gráfico
            print(f"No pude abrir la GUI ({e}). Usando consola.")
            lanzar_cli(a.auto)
