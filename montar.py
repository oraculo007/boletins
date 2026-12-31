# -*- coding: utf-8 -*-
"""Roda no GitHub: monta site/ar.html e site/queimadas.html."""
import os, re, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ALTURA = ("<script>function h(){parent.postMessage({boletim:location.pathname.split('/').pop(),"
          "altura:document.body.scrollHeight+40},'*')}addEventListener('load',h);addEventListener('resize',h)</script>")
Path("site").mkdir(exist_ok=True)
falhas = []
for nome, script, saida in (("ar", "gerar_pagina.py", "qualidade_ar.html"),
                            ("queimadas", "gerar_queimadas.py", "queimadas.html")):
    destino = Path("site") / f"{nome}.html"
    if nome == "queimadas" and os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":  # uma vez por dia basta; nas outras horas mantém a que está no ar
        agora = datetime.now(timezone(timedelta(hours=-3)))
        try:
            urllib.request.urlretrieve(os.environ["URL_SITE"] + "/queimadas.html", destino)
            pronta = f"24 horas, {agora - timedelta(days=1):%d/%m/%Y}" in destino.read_text(encoding="utf-8")
            if pronta or agora.hour < 10:
                continue
        except Exception as erro:
            print("sem versão anterior:", erro)
    if subprocess.run([sys.executable, script]).returncode == 0 and Path(saida).exists():
        pagina = Path(saida).read_text(encoding="utf-8")
        pagina = re.sub(r"@media\(prefers-color-scheme:dark\)\{:root\{[^}]*\}\}", "", pagina)
        destino.write_text(pagina + ALTURA, encoding="utf-8")
    else:
        falhas.append(nome)
        try:  # mantém a versão que já está no ar
            urllib.request.urlretrieve(os.environ["URL_SITE"] + f"/{nome}.html", destino)
        except Exception as erro:
            print("sem versão anterior:", erro)
Path("falhas.txt").write_text(" ".join(falhas))
