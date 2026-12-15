#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Fusiona el .db que generaste en Colab con el conocimiento.db de BitAI SIN borrar lo que ya aprendió
(lo enseñado por Gemini y por ti se conserva; lo repetido se ignora).

Uso (por SSH, dentro de la carpeta BitAI y con el virtualenv activado):
    DATA_DIR=/home/TU_USUARIO/BitAI-data python fusionar_db.py /home/TU_USUARIO/aporte.db
Opcional: segundo argumento = ruta del .db destino.
"""
import hashlib
import sqlite3
import sys

import ia_siempre_datos as core

if len(sys.argv) < 2:
    sys.exit(__doc__)
origen = sys.argv[1]
destino = sys.argv[2] if len(sys.argv) > 2 else core.DB_PATH

kb = core.Conocimiento(destino)  # crea las tablas si faltan
src = sqlite3.connect(f"file:{origen}?mode=ro", uri=True)
nuevos = repetidos = 0
with kb.lock:
    for texto, titulo, url, org, fecha in src.execute("SELECT texto,titulo,url,origen,fecha FROM chunks"):
        h = hashlib.sha1(texto.encode("utf-8")).hexdigest()
        if kb.con.execute("INSERT OR IGNORE INTO vistos(hash) VALUES (?)", (h,)).rowcount:
            kb.con.execute("INSERT INTO chunks(texto,titulo,url,origen,fecha) VALUES (?,?,?,?,?)",
                           (texto, titulo, url, org, fecha))
            nuevos += 1
        else:
            repetidos += 1
        if (nuevos + repetidos) % 5000 == 0:
            kb.con.commit()
            print(f"  …{nuevos + repetidos} revisados")
    try:
        for url, fecha in src.execute("SELECT url, fecha FROM paginas"):
            kb.con.execute("INSERT OR IGNORE INTO paginas(url,fecha) VALUES (?,?)", (url, fecha))
    except sqlite3.Error:
        pass
    kb.con.commit()
    kb.con.execute("INSERT INTO chunks(chunks) VALUES('optimize')")
    kb.con.commit()
print(f"Listo: {nuevos} fragmentos nuevos, {repetidos} repetidos ignorados. Total ahora: {kb.stats()}")
