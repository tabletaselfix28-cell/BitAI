#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Una pasada de auto-aprendizaje y termina. Pensado para una TAREA PROGRAMADA.
Uso:  python aprender_auto.py [cuantos_temas]      (por defecto 2)"""
import random
import sys

import ia_siempre_datos as core

c = core.Cerebro()
temas = c.cfg.get("temas_auto") or []
n = int(sys.argv[1]) if len(sys.argv) > 1 else 2
for t in random.sample(temas, min(n, len(temas))):
    print(f"Aprendiendo: {t}")
    c.rastreador.aprender(t)
print(c.kb.stats())
