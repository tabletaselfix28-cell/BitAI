#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web de la IA (Flask)
====================
  /        -> página pública: cualquiera puede preguntarle.
  /admin   -> configuración: para ENSEÑARLE hay que entrar con CÓDIGO + CONTRASEÑA.

Local:      python app.py            (http://127.0.0.1:5000)
Producción: gunicorn app:app --workers 1 --threads 8 --timeout 120
            (¡1 solo worker! el auto-aprendizaje vive en memoria del proceso)

Credenciales nuevas:  python app.py --nuevas-credenciales
Variables opcionales: NOMBRE_IA, GEMINI_API_KEY, DATA_DIR, SECURE_COOKIES=1, SIN_HILOS=1 (alwaysdata/uWSGI)
"""
import collections
import hashlib
import html
import json
import os
import random
import re
import secrets
import sys
import threading
import time
from datetime import timedelta

from flask import (Flask, flash, get_flashed_messages, jsonify, redirect,
                   render_template_string, request, session)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import ia_siempre_datos as core

NOMBRE = os.environ.get("NOMBRE_IA", "BitAI")
SIN_HILOS = os.environ.get("SIN_HILOS") == "1"
ADMIN_PATH = os.environ.get("ADMIN_FILE", os.path.join(core.BASE, "admin.json"))


# --------------------------------------------------------------------------- credenciales
def generar_credenciales():
    """Crea código + contraseña aleatorios. Guarda SOLO sus hashes. Devuelve el texto plano."""
    letras = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    clave_alfa = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    codigo = "-".join("".join(secrets.choice(letras) for _ in range(4)) for _ in range(3))
    clave = "".join(secrets.choice(clave_alfa) for _ in range(16))
    datos = {
        "codigo_hash": generate_password_hash(codigo.replace("-", "")),
        "clave_hash": generate_password_hash(clave),
        "secret_key": secrets.token_hex(32),
    }
    with open(ADMIN_PATH, "w", encoding="utf-8") as f:
        json.dump(datos, f, indent=2)
    return codigo, clave


def cargar_admin():
    if not os.path.exists(ADMIN_PATH):
        codigo, clave = generar_credenciales()
        print("=" * 60)
        print(" CREDENCIALES DE ADMIN (guárdalas, no se vuelven a mostrar)")
        print(f"   Código:     {codigo}")
        print(f"   Contraseña: {clave}")
        print("=" * 60)
    with open(ADMIN_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


ADMIN = cargar_admin()

# --------------------------------------------------------------------------- app
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.secret_key = ADMIN["secret_key"]
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SECURE_COOKIES") == "1",
    MAX_CONTENT_LENGTH=64 * 1024,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
)

LOGS = collections.deque(maxlen=200)


def log(m):
    LOGS.append(f"{time.strftime('%H:%M:%S')} {m}")


cerebro = core.Cerebro(log=log)
estado = {"auto": None}
cupo = threading.BoundedSemaphore(4)  # máximo 4 preguntas "pensando" a la vez


def guardar_cfg():
    c = dict(cerebro.cfg)
    envk = os.environ.get("GEMINI_API_KEY")
    if envk and c.get("gemini_api_key") == envk:
        c["gemini_api_key"] = ""  # no escribir en disco la key que viene del entorno
    core.guardar_config(c)


# --------------------------------------------------------------------------- auto-aprendizaje
# No usa hilos: se dispara "al cerrar" cualquier visita a / o /admin (tras enviar la respuesta),
# y cada 60 s mientras tengas el panel abierto. Una tabla `meta` coordina varios procesos.
with cerebro.kb.lock:
    cerebro.kb.con.execute("CREATE TABLE IF NOT EXISTS meta(clave TEXT PRIMARY KEY, valor TEXT)")
    cerebro.kb.con.execute("INSERT OR IGNORE INTO meta VALUES ('auto_ultimo','0')")
    cerebro.kb.con.execute("INSERT OR IGNORE INTO meta VALUES ('auto_tema','')")
    cerebro.kb.con.commit()

_cfg_mtime = [0.0]


def refrescar_cfg():
    """Si otro proceso cambió config.json, recargarlo (uWSGI puede tener varios procesos)."""
    try:
        m = os.path.getmtime(core.CONFIG_PATH)
    except OSError:
        return
    if m != _cfg_mtime[0]:
        _cfg_mtime[0] = m
        cerebro.cfg.update(core.cargar_config())


def meta_get(clave):
    with cerebro.kb.lock:
        r = cerebro.kb.con.execute("SELECT valor FROM meta WHERE clave=?", (clave,)).fetchone()
    return r[0] if r else ""


def meta_set(clave, valor):
    with cerebro.kb.lock:
        cerebro.kb.con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (clave, str(valor)))
        cerebro.kb.con.commit()


def intervalo_auto():
    return min(1440, max(5, int(cerebro.cfg.get("intervalo_auto_min", 30)))) * 60


def auto_paso(forzar=False):
    """Una pasada: aprende 1 tema si toca (o siempre, si forzar). Devuelve el tema o None."""
    try:
        refrescar_cfg()
        cfg = cerebro.cfg
        if not forzar and not cfg.get("auto_activo"):
            return None
        temas = cfg.get("temas_auto") or []
        if not temas:
            return None
        ahora = time.time()
        limite = ahora if forzar else ahora - intervalo_auto()
        with cerebro.kb.lock:  # "reclamar" el turno: solo un proceso gana
            cur = cerebro.kb.con.execute(
                "UPDATE meta SET valor=? WHERE clave='auto_ultimo' AND CAST(valor AS REAL) <= ?",
                (str(ahora), limite))
            cerebro.kb.con.commit()
        if cur.rowcount != 1:
            return None
        tema = random.choice(temas)
        meta_set("auto_tema", tema)
        log(f"[auto] aprendiendo sobre: {tema}")
        cerebro.rastreador.aprender(tema, max_paginas=2)
        return tema
    except Exception as e:
        log(f"[auto] error: {e}")
        return None


def estado_auto():
    ult = float(meta_get("auto_ultimo") or 0)
    return {
        "activo": bool(cerebro.cfg.get("auto_activo")),
        "tema": meta_get("auto_tema"),
        "hace_min": round((time.time() - ult) / 60) if ult else None,
        "proxima_min": max(0, round((ult + intervalo_auto() - time.time()) / 60)) if ult else 0,
    }


if not SIN_HILOS:  # si el hosting permite hilos, además corre solo cada minuto
    def _bucle():
        while True:
            time.sleep(60)
            auto_paso()
    threading.Thread(target=_bucle, daemon=True).start()


# --------------------------------------------------------------------------- límites
_hits = collections.defaultdict(collections.deque)
_fallos = collections.defaultdict(collections.deque)


def permitido(clave, maximo, ventana):
    t = time.time()
    d = _hits[clave]
    while d and d[0] < t - ventana:
        d.popleft()
    if len(d) >= maximo:
        return False
    d.append(t)
    return True


def bloqueado_login(ip):
    t = time.time()
    d = _fallos[ip]
    while d and d[0] < t - 600:
        d.popleft()
    return len(d) >= 5


@app.after_request
def disparar_auto(r):
    if (request.method == "GET" and (request.path == "/" or request.path.startswith("/admin"))) or request.path == "/admin/ping":
        r.call_on_close(auto_paso)  # se ejecuta DESPUÉS de enviar la respuesta
    return r


@app.after_request
def cabeceras(r):
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; form-action 'self'")
    if request.path.startswith("/admin"):
        r.headers["Cache-Control"] = "no-store"
    return r


# --------------------------------------------------------------------------- página pública
PUBLICA = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__NOMBRE__</title>
<style>
:root{--bg:#0e1116;--card:#171b22;--line:#262c36;--txt:#e6e9ee;--mut:#8b94a3;--acc:#7c9cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:16px/1.5 system-ui,Segoe UI,sans-serif;
display:flex;flex-direction:column;height:100vh}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;align-items:baseline;gap:12px}
header h1{margin:0;font-size:20px}header span{color:var(--mut);font-size:13px}
#chat{flex:1;overflow:auto;padding:20px;max-width:820px;width:100%;margin:0 auto}
.m{margin:0 0 16px;padding:12px 14px;border-radius:12px;background:var(--card);border:1px solid var(--line);white-space:pre-wrap;word-wrap:break-word}
.m.tu{background:#1d2740;border-color:#2c3a5e;margin-left:14%}
.m a{color:var(--acc)}pre{background:#0a0d12;border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;margin:8px 0;white-space:pre;font-size:13px}.o{display:block;margin-top:8px;font-size:12px;color:var(--mut)}
form{display:flex;gap:8px;padding:14px 20px;border-top:1px solid var(--line);max-width:820px;width:100%;margin:0 auto}
input{flex:1;padding:12px 14px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--txt);font:inherit}
button{padding:0 20px;border:0;border-radius:10px;background:var(--acc);color:#0b1020;font-weight:600;cursor:pointer}
button:disabled{opacity:.5}footer{text-align:center;padding:6px;font-size:12px}footer a{color:var(--mut)}
</style></head><body>
<header><h1>__NOMBRE__</h1><span>Si no lo sé, lo busco en internet. Si sigo sin saberlo, aprendo de Gemini.</span></header>
<div id="chat"><div class="m">Hola, soy __NOMBRE__. Pregúntame lo que quieras.</div></div>
<form id="f"><input id="q" maxlength="300" placeholder="Escribe tu pregunta…" autocomplete="off" autofocus>
<button id="b">Enviar</button></form>
<footer><a href="/admin">Configuración</a></footer>
<script>
const chat=document.getElementById("chat"),f=document.getElementById("f"),q=document.getElementById("q"),b=document.getElementById("b");
function pintar(el,texto){const re=/(https?:\\/\\/[^\\s,]+)/g;texto.split(re).forEach(p=>{
 if(/^https?:\\/\\//.test(p)){const a=document.createElement("a");a.href=p;a.textContent=p;a.target="_blank";a.rel="noopener noreferrer nofollow";el.appendChild(a);}
 else el.appendChild(document.createTextNode(p));});}
function render(el,texto){texto.split("```").forEach((p,i)=>{
 if(i%2===1){const nl=p.indexOf("\n");const pre=document.createElement("pre");const code=document.createElement("code");
  code.textContent=(nl>=0?p.slice(nl+1):p).replace(/\n$/,"");pre.appendChild(code);el.appendChild(pre);}
 else if(p){const sp=document.createElement("span");pintar(sp,p);el.appendChild(sp);}});}
function burbuja(texto,cls,origen){const d=document.createElement("div");d.className="m "+(cls||"");render(d,texto);
 if(origen){const s=document.createElement("span");s.className="o";s.textContent="origen: "+origen;d.appendChild(s);}
 chat.appendChild(d);chat.scrollTop=chat.scrollHeight;return d;}
f.addEventListener("submit",async e=>{e.preventDefault();const t=q.value.trim();if(!t)return;
 q.value="";b.disabled=true;burbuja(t,"tu");const esp=burbuja("Pensando… (si no lo sé, lo busco en internet)");
 try{const r=await fetch("/api/preguntar",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pregunta:t})});
  const j=await r.json();esp.remove();burbuja(j.respuesta||j.error||"Error","",j.origen);}
 catch(err){esp.remove();burbuja("No pude conectar con el servidor.");}
 b.disabled=false;q.focus();});
</script></body></html>""".replace("__NOMBRE__", html.escape(NOMBRE))


@app.get("/")
def inicio():
    return PUBLICA


@app.post("/api/preguntar")
def api_preguntar():
    ip = request.remote_addr or "?"
    if not permitido("q:" + ip, 8, 60) or not permitido("qd:" + ip, 150, 86400):
        return jsonify(error="Demasiadas preguntas seguidas. Espera un momento."), 429
    datos = request.get_json(silent=True) or {}
    pregunta = str(datos.get("pregunta", "")).strip()
    if not pregunta or len(pregunta) > 300:
        return jsonify(error="Pregunta vacía o demasiado larga (máx. 300)."), 400
    if not cupo.acquire(blocking=False):
        return jsonify(error="Estoy ocupada aprendiendo; intenta en unos segundos."), 503
    try:
        resp, origen = cerebro.responder(
            pregunta,
            permitir_web=cerebro.cfg.get("publico_web", True),
            permitir_gemini=cerebro.cfg.get("publico_gemini", True))
        return jsonify(respuesta=resp, origen=origen)
    except Exception as e:
        log(f"[error] {e}")
        return jsonify(error="Ocurrió un error interno."), 500
    finally:
        cupo.release()


# --------------------------------------------------------------------------- admin
LOGIN = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Acceso · {{ nombre }}</title>
<style>body{margin:0;background:#0e1116;color:#e6e9ee;font:16px system-ui,sans-serif;display:grid;place-items:center;height:100vh}
form{background:#171b22;border:1px solid #262c36;border-radius:14px;padding:28px;width:min(360px,92vw)}
h1{margin:0 0 4px;font-size:20px}p{color:#8b94a3;margin:0 0 18px;font-size:14px}
label{display:block;font-size:13px;color:#8b94a3;margin:12px 0 4px}
input{width:100%;padding:11px 12px;border-radius:9px;border:1px solid #262c36;background:#0e1116;color:#e6e9ee;font:inherit}
button{width:100%;margin-top:18px;padding:12px;border:0;border-radius:9px;background:#7c9cff;color:#0b1020;font-weight:700;cursor:pointer}
.e{background:#3a1d22;border:1px solid #6b2b35;padding:9px 12px;border-radius:9px;font-size:14px;margin-bottom:6px}a{color:#8b94a3;font-size:13px}</style></head><body>
<form method="post"><h1>Configuración de {{ nombre }}</h1><p>Necesitas el código y la contraseña para enseñarle.</p>
{% for m in mensajes %}<div class="e">{{ m }}</div>{% endfor %}
<label>Código</label><input name="codigo" autocomplete="off" autofocus required>
<label>Contraseña</label><input name="clave" type="password" autocomplete="current-password" required>
<input type="hidden" name="csrf" value="{{ csrf }}">
<button>Entrar</button><p style="margin-top:14px"><a href="/">← Volver</a></p></form></body></html>"""

PANEL = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Panel · {{ nombre }}</title>
<style>
:root{--bg:#0e1116;--card:#171b22;--line:#262c36;--txt:#e6e9ee;--mut:#8b94a3;--acc:#7c9cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.5 system-ui,Segoe UI,sans-serif}
.w{max-width:980px;margin:0 auto;padding:20px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
h1{margin:0;font-size:22px}h2{margin:0 0 10px;font-size:16px}a{color:var(--acc)}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.c{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.s b{display:block;font-size:24px}.s span{color:var(--mut);font-size:12px}
label{display:block;font-size:12px;color:var(--mut);margin:10px 0 3px}
input[type=text],input[type=password],input[type=number],textarea{width:100%;padding:9px 11px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--txt);font:inherit}
textarea{min-height:80px;resize:vertical}
button{padding:9px 16px;border:0;border-radius:8px;background:var(--acc);color:#0b1020;font-weight:700;cursor:pointer;margin-top:12px}
button.r{background:#e5707e}button.l{background:#2a313d;color:var(--txt)}
.ok{background:#16301f;border:1px solid #2a6b3d;padding:9px 12px;border-radius:9px;margin-bottom:10px}
.row{display:flex;gap:10px;align-items:flex-start;border-top:1px solid var(--line);padding:9px 0;font-size:13px}
.row div{flex:1;word-break:break-word}.row small{color:var(--mut)}.row form{margin:0}.row button{margin:0;padding:5px 10px}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;max-height:220px;overflow:auto;font-size:12px;margin:0;white-space:pre-wrap}
.t{display:flex;gap:8px;align-items:center;margin-top:8px}.t input{width:auto}
</style></head><body><div class="w">
<header><h1>⚙ Panel de {{ nombre }}</h1><div><a href="/">Ver página</a> · <form method="post" style="display:inline">
<input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="salir">
<button class="l" style="margin:0;padding:5px 12px">Salir</button></form></div></header>
{% for m in mensajes %}<div class="ok">{{ m }}</div>{% endfor %}

<div class="g">
 <div class="c s"><b>{{ st.total }}</b><span>fragmentos totales</span></div>
 <div class="c s"><b>{{ st.web }}</b><span>de la web</span></div>
 <div class="c s"><b>{{ st.gemini }}</b><span>enseñados por Gemini</span></div>
 <div class="c s"><b>{{ st.manual }}</b><span>enseñados por ti</span></div>
 <div class="c s"><b>{{ st.wiki }}</b><span>de Wikipedia</span></div>
 <div class="c s"><b>{{ st.docs + st.codigo }}</b><span>programación (docs y código)</span></div>
 <div class="c s"><b>{{ 'ON' if auto else 'OFF' }}</b><span>auto-aprendizaje</span></div>
</div>

<div class="c"><h2>📝 Enseñarle tú mismo</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="ensenar">
<label>Pregunta</label><input type="text" name="pregunta" maxlength="300" required>
<label>Respuesta correcta</label><textarea name="respuesta" maxlength="3000" required></textarea>
<button>Guardar</button></form></div>

<div class="c"><h2>💎 Que Gemini le enseñe</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="gemini_ensenar">
<label>Pregunta o tema (Gemini responde y se guarda)</label><input type="text" name="pregunta" maxlength="300" required>
<button>Preguntar a Gemini y guardar</button></form></div>

<div class="c"><h2>🌐 Mandarla a investigar un tema en internet</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="aprender">
<label>Tema</label><input type="text" name="tema" maxlength="120" required>
<button>Investigar (en segundo plano)</button></form></div>

<div class="c"><h2>🔑 API key de Gemini</h2>
<p style="color:var(--mut);margin:0 0 6px">{{ 'Configurada ✔ (termina en ' + keyfin + ')' if keyfin else 'No configurada ✘' }}</p>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="api_key">
<input type="password" name="key" placeholder="Pega aquí la nueva API key" autocomplete="off" required>
<button>Guardar key</button></form></div>

<div class="c"><h2>🔧 Ajustes</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="ajustes">
<div class="t"><input type="checkbox" name="publico_web" id="pw" {{ 'checked' if cfg.get('publico_web', True) }}>
<label for="pw" style="margin:0;font-size:14px;color:var(--txt)">El público puede disparar búsquedas en internet</label></div>
<div class="t"><input type="checkbox" name="publico_gemini" id="pg" {{ 'checked' if cfg.get('publico_gemini', True) }}>
<label for="pg" style="margin:0;font-size:14px;color:var(--txt)">El público puede disparar consultas a Gemini (gasta tu cuota)</label></div>
<label>Modelo de Gemini</label><input type="text" name="modelo" value="{{ cfg.get('gemini_model') }}">
<label>Umbral de confianza (0.3 – 1.0). Más alto = más exigente antes de responder con lo que ya sabe</label>
<input type="number" step="0.05" min="0.3" max="1" name="umbral" value="{{ cfg.get('umbral_confianza') }}">
<label>Cada cuántos minutos aprende sola (5 – 1440)</label>
<input type="number" min="5" max="1440" name="intervalo" value="{{ cfg.get('intervalo_auto_min') }}">
<label>Temas del auto-aprendizaje (uno por línea)</label>
<textarea name="temas">{{ cfg.get('temas_auto', [])|join('\\n') }}</textarea>
<button>Guardar ajustes</button></form>
<p id="estado-auto" style="color:var(--mut);margin:14px 0 0;font-size:13px">
{% if au.activo %}🟢 ON · último tema: {{ au.tema or '—' }}{% if au.hace_min is not none %} (hace {{ au.hace_min }} min){% endif %} · próxima pasada en ~{{ au.proxima_min }} min
{% else %}⚪ OFF{% endif %}</p>
<div style="display:flex;gap:8px;flex-wrap:wrap">
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="auto">
<button class="{{ 'r' if au.activo else '' }}">{{ 'Apagar' if au.activo else 'Encender' }} auto-aprendizaje</button></form>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="auto_ahora">
<button class="l">Aprender un tema ahora</button></form></div></div>
<script>
{% if au.activo %}
setInterval(function(){ fetch("/admin/ping",{method:"POST",headers:{"X-CSRF":"{{ csrf }}"}})
 .then(function(r){return r.json()}).then(function(j){
  var e=document.getElementById("estado-auto"); if(!e||!j.activo)return;
  e.textContent="🟢 ON · último tema: "+(j.tema||"—")+(j.hace_min!==null?" (hace "+j.hace_min+" min)":"")+" · próxima pasada en ~"+j.proxima_min+" min";
 }).catch(function(){}); }, 60000);
{% endif %}
</script>

<div class="c"><h2>🧹 Limpiar memoria de la web</h2>
<p style="color:var(--mut);margin:0">Borra lo que scrapeó de internet (útil si aprendió basura). Lo enseñado por Gemini y por ti se conserva.</p>
<form method="post" onsubmit="return confirm('¿Borrar todo lo aprendido de la web?')"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="accion" value="vaciar_web"><button class="r">Vaciar lo aprendido de la web</button></form></div>

<div class="c"><h2>📚 Lo último que le enseñaron (Gemini / tú)</h2>
{% for r in ensenado %}<div class="row"><div><b>{{ r[2] }}</b> <small>· {{ r[1] }}</small><br><small>{{ r[3] }}</small></div>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="accion" value="borrar">
<input type="hidden" name="id" value="{{ r[0] }}"><button class="r">Borrar</button></form></div>
{% else %}<small style="color:var(--mut)">Aún nada.</small>{% endfor %}</div>

<div class="c"><h2>🧾 Registro</h2><pre>{{ logs }}</pre></div>
</div></body></html>"""


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


def csrf_ok():
    return secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x"))


@app.post("/admin/ping")
def admin_ping():
    ok = session.get("admin") and secrets.compare_digest(request.headers.get("X-CSRF", ""), session.get("csrf", "x"))
    if not ok:
        return jsonify(error="no autorizado"), 403
    return jsonify(estado_auto())  # además, al cerrar esta respuesta se dispara auto_paso()


@app.route("/admin/login", methods=["GET", "POST"])
@app.route("/admin", methods=["GET", "POST"])
def admin():
    ip = request.remote_addr or "?"
    # ---- sin sesión: pedir código + contraseña
    if not session.get("admin"):
        if request.method == "POST":
            if bloqueado_login(ip):
                flash("Demasiados intentos. Espera 10 minutos.")
            elif not csrf_ok():
                flash("Sesión caducada, intenta de nuevo.")
            else:
                cod = re.sub(r"[\s-]", "", request.form.get("codigo", "")).upper()
                clave = request.form.get("clave", "")
                a = check_password_hash(ADMIN["codigo_hash"], cod)
                b = check_password_hash(ADMIN["clave_hash"], clave)
                if a and b:
                    session.clear()
                    session["admin"] = True
                    session.permanent = True
                    csrf_token()
                    log(f"[admin] acceso desde {ip}")
                    return redirect("/admin")
                _fallos[ip].append(time.time())
                log(f"[admin] intento fallido desde {ip}")
                time.sleep(1)
                flash("Código o contraseña incorrectos.")
        return render_template_string(LOGIN, nombre=NOMBRE, csrf=csrf_token(),
                                      mensajes=get_flashed_messages())

    # ---- con sesión: acciones
    if request.method == "POST":
        if not csrf_ok():
            flash("Token inválido, recarga la página.")
            return redirect("/admin")
        accion = request.form.get("accion", "")
        f = request.form
        if accion == "salir":
            session.clear()
            return redirect("/admin")
        elif accion == "ensenar":
            p, r = f.get("pregunta", "").strip()[:300], f.get("respuesta", "").strip()[:3000]
            if p and r:
                nuevo = cerebro.ensenar(p, r)
                flash("Aprendido ✔" if nuevo else "Ya sabía exactamente eso.")
        elif accion == "gemini_ensenar":
            p = f.get("pregunta", "").strip()[:300]
            try:
                r = core.preguntar_gemini(p, cerebro.cfg)
                cerebro.kb.agregar(f"Pregunta: {p}\nRespuesta: {r}", p, "", "gemini")
                flash("Gemini le enseñó: " + r[:300] + ("…" if len(r) > 300 else ""))
            except Exception as e:
                flash(f"Error con Gemini: {e}")
        elif accion == "aprender":
            tema = f.get("tema", "").strip()[:120]
            if tema:
                if SIN_HILOS:  # hosting tipo uWSGI: sin hilos en segundo plano, se hace en el momento
                    n = cerebro.rastreador.aprender(tema)
                    flash(f"Investigué «{tema}»: {n} fragmentos nuevos ✔")
                else:
                    threading.Thread(target=cerebro.rastreador.aprender, args=(tema,), daemon=True).start()
                    flash(f"Investigando «{tema}» en segundo plano. Mira el registro en unos segundos.")
        elif accion == "api_key":
            k = f.get("key", "").strip()
            if k:
                cerebro.cfg["gemini_api_key"] = k
                guardar_cfg()
                flash("API key guardada ✔")
        elif accion == "ajustes":
            cfg = cerebro.cfg
            cfg["publico_web"] = "publico_web" in f
            cfg["publico_gemini"] = "publico_gemini" in f
            modelo = re.sub(r"[^A-Za-z0-9._-]", "", f.get("modelo", ""))
            if modelo:
                cfg["gemini_model"] = modelo
            try:
                cfg["umbral_confianza"] = min(1.0, max(0.3, float(f.get("umbral", 0.6))))
                cfg["intervalo_auto_min"] = min(1440, max(5, int(f.get("intervalo", 30))))
            except ValueError:
                pass
            temas = [t.strip()[:80] for t in f.get("temas", "").splitlines() if t.strip()]
            cfg["temas_auto"] = temas[:600]
            guardar_cfg()
            flash("Ajustes guardados ✔")
        elif accion == "auto":
            cerebro.cfg["auto_activo"] = not cerebro.cfg.get("auto_activo", False)
            guardar_cfg()
            if cerebro.cfg["auto_activo"]:
                flash(f"Auto-aprendizaje encendido ✔ Aprenderá un tema cada {intervalo_auto() // 60} min "
                      "mientras el sitio reciba visitas o tengas este panel abierto.")
            else:
                flash("Auto-aprendizaje apagado.")
        elif accion == "auto_ahora":
            t = auto_paso(forzar=True)
            flash(f"Aprendí sobre «{t}» ✔" if t else "No hay temas en la lista (agrégalos en Ajustes).")
        elif accion == "vaciar_web":
            n = cerebro.kb.vaciar_web()
            flash(f"Borré {n} fragmentos aprendidos de la web (lo de Gemini y lo tuyo se conserva).")
        elif accion == "borrar":
            try:
                rid = int(f.get("id", ""))
                with cerebro.kb.lock:
                    fila = cerebro.kb.con.execute(
                        "SELECT texto FROM chunks WHERE rowid=? AND origen IN ('manual','gemini')",
                        (rid,)).fetchone()
                    if fila:
                        h = hashlib.sha1(fila[0].encode("utf-8")).hexdigest()
                        cerebro.kb.con.execute("DELETE FROM chunks WHERE rowid=?", (rid,))
                        cerebro.kb.con.execute("DELETE FROM vistos WHERE hash=?", (h,))
                        cerebro.kb.con.commit()
                        flash("Borrado ✔")
            except ValueError:
                pass
        return redirect("/admin")

    st = collections.defaultdict(int, cerebro.kb.stats())
    with cerebro.kb.lock:
        ensenado = cerebro.kb.con.execute(
            "SELECT rowid, origen, titulo, substr(texto,1,220) FROM chunks "
            "WHERE origen IN ('manual','gemini') ORDER BY rowid DESC LIMIT 30").fetchall()
    key = cerebro.cfg.get("gemini_api_key", "")
    return render_template_string(
        PANEL, nombre=NOMBRE, csrf=csrf_token(), mensajes=get_flashed_messages(), st=st,
        auto=bool(cerebro.cfg.get("auto_activo")), au=estado_auto(), cfg=cerebro.cfg, ensenado=ensenado,
        keyfin=key[-4:] if key else "", logs="\n".join(list(LOGS)[-60:]) or "(vacío)")


if __name__ == "__main__":
    if "--nuevas-credenciales" in sys.argv:
        c, k = generar_credenciales()
        print(f"Código:     {c}\nContraseña: {k}\n(Reinicia el servidor para aplicarlas.)")
    else:
        app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), threaded=True)
