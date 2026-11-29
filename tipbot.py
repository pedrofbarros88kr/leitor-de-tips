#!/usr/bin/env python3
"""Leitor de tips do Telegram -> planilha "PB Trading – Tipsters".

Comandos:
  python3 tipbot.py configurar_web  configuração pelo navegador (recomendado)
  python3 tipbot.py assistente   configuração guiada pelo Terminal
  python3 tipbot.py ia <chave>   liga a leitura por IA para formatos novos e prints
  python3 tipbot.py configurar   pede api_id, api_hash e a URL do receptor; gera o token
  python3 tipbot.py entrar       faz o login no Telegram (código chega no app)
  python3 tipbot.py listar       lista seus chats e canais com o número de cada um
  python3 tipbot.py canal <número> <tipster>   liga um canal a um tipster
  python3 tipbot.py tirar <tipster>   para de ler os canais desse tipster
  python3 tipbot.py testar       manda uma mensagem de teste para a planilha
  python3 tipbot.py rodar        fica escutando (busca primeiro o que chegou enquanto estava desligado)
  python3 tipbot.py painel       abre o painel no navegador (o leitor precisa estar rodando)
  python3 tipbot.py resultados   procura agora o placar das apostas sem resultado (ESPN)
  python3 tipbot.py instalar     deixa rodando sozinho sempre que o Mac liga
  python3 tipbot.py desinstalar  para de rodar sozinho

Tudo que é secreto (chave do Telegram, sessão, token) fica em ~/.tipbot e nunca sai do Mac,
a não ser o texto das mensagens dos canais escolhidos, que vai para a planilha.
"""
import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.request
from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path.home() / ".tipbot"
CONFIG = BASE / "config.json"
STATE = BASE / "estado.json"
SESSION = str(BASE / "sessao")
LOG = BASE / "tipbot.log"
TZ = ZoneInfo("America/Sao_Paulo")
LABEL = "com.pbtrading.tipbot"


def load(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save(path, data):
    BASE.mkdir(mode=0o700, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def log(msg):
    BASE.mkdir(mode=0o700, exist_ok=True)
    line = f"{__import__('datetime').datetime.now(TZ):%d/%m %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


# ---------------------------------------------------------------- parsers
# Cada parser devolve uma LISTA de tips (uma mensagem pode ter várias) ou [].
# Campos: data (AAAA-MM-DD), hora (HH:MM, horário de Brasília), esporte, liga, jogo, aposta, tipo, odd, stake,
# e opcionalmente tipster (quando a tip é de outro tipster, ex.: cavalos postados no canal do Javier).

def num(s):
    return float(s.replace(",", "."))


def fmt_linha(x):
    s = ("%g" % x).replace(".", ",")
    return s if s.startswith("-") else "+" + s if x != 0 else "0"


def tipo_de(aposta):
    a = aposta.upper()
    if "CARTÕES" in a or "CARTOES" in a or "CARDS" in a or "KORT" in a:
        return "Cartões"
    if "ESCANTEIO" in a or "HJØRNE" in a or "CORNER" in a:
        return "Escanteios"
    if "BTTS" in a or "AMBAS" in a or "BEGGE HOLD" in a:
        return "Outro"
    if re.search(r"OVER|UNDER|GOL|MÅL|MENOS DE|MAIS DE", a):
        return "Gols"
    if "_AH" in a or "ASIAN" in a or "DNB" in a or "DRAW-NO-BET" in a:
        return "Handicap asiático"
    if a.startswith(("HOME", "AWAY", "DRAW")):
        return "1X2"
    return "Outro"


# Willy (Kickoff Pinnacle BOT), uma ou mais linhas:
#   2026-11-08 16:15:00 France Ligue 1  Angers vs Nice OVER2_5 @ 1.72
WILLY = re.compile(
    r"(?P<data>\d{4}-\d{2}-\d{2})\s+(?P<hora>\d{2}:\d{2})(?::\d{2})?\s+"
    r"(?P<resto>.+?)\s+(?P<aposta>[A-Z][A-Z0-9_]*(?:[-+]?\d+(?:[.,]\d+)?)?)\s*@\s*(?P<odd>\d+(?:[.,]\d+)?)"
)


def parse_willy(text):
    tips = []
    for linha in text.splitlines():
        m = WILLY.search(linha)
        if not m:
            continue
        resto = m.group("resto").strip()
        partes = re.split(r"\s{2,}", resto, maxsplit=1)
        liga, jogo = (partes[0], partes[1]) if len(partes) == 2 else ("", resto)
        aposta = m.group("aposta").replace(".", ",")
        tips.append({
            "data": m.group("data"), "hora": m.group("hora"), "esporte": "Futebol",
            "liga": liga.strip(), "jogo": jogo.strip(), "aposta": aposta,
            "tipo": tipo_de(aposta), "odd": num(m.group("odd")), "stake": 1,
        })
    return tips


# Tipstrr (Javier e Daily Insider Horse Tip)
MESES_EN = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
DATA_EN = re.compile(r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(\d{1,2})\s+([a-z]+)(?:\s+(\d{1,2}:\d{2}))?", re.I)
ODD_TIPSTRR = re.compile(r"(\d+(?:[.,]\d+)?)\s+with\s+(.+)", re.I)


def data_en(linha, ref):
    m = DATA_EN.search(linha)
    if not m or m.group(2).lower() not in MESES_EN:
        return None, None
    mes, dia = MESES_EN[m.group(2).lower()], int(m.group(1))
    ano = ref.year + (1 if mes < ref.month - 6 else 0)
    return f"{ano:04d}-{mes:02d}-{dia:02d}", m.group(3)


def mercado_tipstrr(jogo, mercado):
    """'Over/under - Over 2.5' -> OVER2_5 ; 'Asian handicap - Cadiz 0.5' -> AWAY_AH+0,5 ; etc."""
    casa, _, fora = jogo.partition(" v ")
    tipo_m, _, sel = mercado.partition(" - ")
    t, sel = tipo_m.strip().lower(), sel.strip()
    if t.startswith("over/under"):
        m = re.match(r"(over|under)\s+(\d+(?:[.,]\d+)?)", sel, re.I)
        if m:
            return f"{m.group(1).upper()}{m.group(2).replace('.', '_').replace(',', '_')}"
    if t.startswith("asian handicap"):
        m = re.match(r"(.+?)\s+([-+]?\d+(?:[.,]\d+)?)$", sel)
        if m:
            lado = "HOME" if m.group(1).strip().lower() == casa.strip().lower() else "AWAY"
            return f"{lado}_AH{fmt_linha(num(m.group(2)))}"
    if t.startswith("match winner"):
        if sel.lower() == casa.strip().lower():
            return "HOME"
        if sel.lower() == fora.strip().lower():
            return "AWAY"
        return "DRAW"
    if t.startswith("both teams to score"):
        return "BTTS (ambas marcam)" if sel.lower().startswith("y") else "BTTS não"
    return mercado.strip()


def parse_tipstrr(text, ref):
    if "NEW TIP ALERT" not in text.upper():
        return []
    linhas = [l.strip() for l in text.splitlines() if l.strip()]
    corpo = [l for l in linhas if not re.search(r"new tip alert|view tip|speedybet|javier rey", l, re.I)]
    stake = 1
    # cavalo
    if any("HORSE TIP" in l.upper() for l in linhas):
        dia = hora = local = cavalo = None
        odd = None
        for i, l in enumerate(corpo):
            d, _ = data_en(l, ref)
            if d:
                dia = d
                continue
            m = re.match(r"(\d{1,2}:\d{2})\s+(.+)", l)
            if m and not local:
                hora, local = m.group(1), m.group(2)
                continue
            mo = ODD_TIPSTRR.search(l)
            if mo:
                odd = num(mo.group(1))
                continue
            if l.lower().startswith("stake") or "HORSE TIP" in l.upper():
                continue
            if local and not cavalo:
                cavalo = re.split(r"\s*\|\s*|\s+Stake:", l)[0].strip()
        if not (cavalo and odd):
            return []
        return [{"tipster": "Cavalos", "data": dia, "hora": hora, "esporte": "Turfe", "liga": local or "",
                 "jogo": f"{local} {hora}" if local else "", "aposta": f"{cavalo} (vencedor)", "tipo": "Cavalos",
                 "odd": odd, "stake": 1}]
    # dupla / tripla
    if corpo and re.match(r"(double|treble|accumulator)\s+with", corpo[0], re.I):
        pernas, odd_total, dia, hora = [], 1.0, None, None
        i = 1
        while i < len(corpo):
            if " v " in corpo[i] and i + 3 < len(corpo):
                jogo, liga, quando, mercado = corpo[i], corpo[i + 1], corpo[i + 2], corpo[i + 3]
                d, h = data_en(quando, ref)
                dia, hora = dia or d, hora or h
                o = None
                if i + 4 < len(corpo) and re.match(r"^\d+(?:[.,]\d+)?$", corpo[i + 4]):
                    o = num(corpo[i + 4])
                    odd_total *= o
                pernas.append(f"{jogo} {mercado_tipstrr(jogo, mercado)}" + (f" @{o:g}" if o else ""))
                i += 5
            else:
                i += 1
        if not pernas:
            return []
        return [{"data": dia, "hora": hora, "esporte": "Futebol", "liga": "Múltipla",
                 "jogo": " + ".join(pernas), "aposta": "Dupla" if len(pernas) == 2 else f"Múltipla ({len(pernas)})",
                 "tipo": "Outro", "odd": round(odd_total, 3), "stake": stake}]
    # simples: jogo / liga / data / mercado / stake / odd
    jogo = next((l for l in corpo if " v " in l), None)
    if not jogo:
        return []
    i = corpo.index(jogo)
    liga = corpo[i + 1] if i + 1 < len(corpo) else ""
    dia, hora = data_en(corpo[i + 2], ref) if i + 2 < len(corpo) else (None, None)
    mercado = corpo[i + 3] if i + 3 < len(corpo) else ""
    odd = None
    for l in corpo[i:]:
        mo = ODD_TIPSTRR.search(l)
        if mo:
            odd = num(mo.group(1))
            break
    if odd is None:
        return []
    aposta = mercado_tipstrr(jogo, mercado)
    return [{"data": dia, "hora": hora, "esporte": "Futebol", "liga": liga, "jogo": jogo.replace(" v ", " vs "),
             "aposta": aposta, "tipo": tipo_de(aposta), "odd": odd, "stake": stake}]


# Monetos (dinamarquês ou português)
MESES_DK = {"januar": 1, "februar": 2, "marts": 3, "april": 4, "maj": 5, "juni": 6, "juli": 7, "august": 8,
            "september": 9, "oktober": 10, "november": 11, "december": 12,
            "janeiro": 1, "fevereiro": 2, "março": 3, "abril": 4, "maio": 5, "junho": 6, "julho": 7,
            "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12}


def parse_monetos(text, ref):
    if not re.search(r"spilforslag|sugestão de aposta", text, re.I):
        return []  # ignora podcast/Fidusjagten e avisos
    if re.search(r"fidusjagten|podcast", text.split("\n")[0], re.I):
        return []
    jogo = liga = sel = None
    odd = None
    dia = hora = None
    for l in text.splitlines():
        l = l.strip()
        if l.startswith("⚽"):
            jogo = l.lstrip("⚽️ ").replace(" - ", " vs ").replace("-", " vs ", 1) if " - " not in l and "-" in l else l.lstrip("⚽️ ").replace(" - ", " vs ")
        elif l.startswith("🏆"):
            liga = l.lstrip("🏆 ").strip()
        elif l.startswith("📅"):
            m = re.search(r"(\d{1,2})\.?\s*(?:de\s+)?([a-zçø]+)(?:,|\s)+(?:klokken\s+)?(\d{1,2})[.:](\d{2})", l, re.I)
            if m and m.group(2).lower() in MESES_DK:
                mes, d = MESES_DK[m.group(2).lower()], int(m.group(1))
                h, mi = int(m.group(3)) - 4, int(m.group(4))  # horário dinamarquês (UTC+1) -> Brasília (UTC-3)
                from datetime import date, timedelta
                ano = ref.year + (1 if mes < ref.month - 6 else 0)
                dt = date(ano, mes, d)
                if h < 0:
                    h += 24
                    dt -= timedelta(days=1)
                dia, hora = dt.isoformat(), f"{h:02d}:{mi:02d}"
        elif l.startswith("⭐") and "spilforslag" not in l.lower() and "sugestão" not in l.lower():
            sel = l.lstrip("⭐️ ").strip()
        elif re.match(r"^[✅☑️]", l) or l.lower().lstrip("✅☑️ ").startswith("odds"):
            m = re.search(r"odds?\s*(\d+(?:[.,]\d+)?)", l, re.I)
            if m:
                odd = num(m.group(1))
    if not (jogo and sel and odd):
        return []
    return [{"data": dia, "hora": hora, "esporte": "Futebol", "liga": liga or "", "jogo": jogo.strip(),
             "aposta": sel, "tipo": tipo_de(sel), "odd": odd, "stake": 1}]


# LL Tips / La Casa (cartões ao vivo e pré-live)
def parse_cartoes(text, ref):
    m = re.search(r"(OVER|UNDER)\s+(\d+(?:[.,]\d+)?)\s+CART", text, re.I)
    jogo = re.search(r"⚽️?\s*(.+)", text)
    odd = re.search(r"@\s*(\d+(?:[.,]\d+)?)", text)
    if not (m and jogo and odd):
        return []
    linha_casa = re.search(r":\s*(Over|Under)\s+(\d+(?:[.,]\d+)?)\s*@", text, re.I)  # a linha que vale é a da odd
    lado, linha = (linha_casa.group(1), linha_casa.group(2)) if linha_casa else (m.group(1), m.group(2))
    liga = re.search(r"🏆\s*(.+)", text)
    stake = re.search(r"Entrada:\s*(\d+(?:[.,]\d+)?)", text)
    minuto = re.search(r"⏱️?\s*(\d+)[’']", text)
    pre = re.search(r"📅\s*(\d{1,2})/(\d{1,2})\s*às\s*(\d{1,2}:\d{2})", text)
    aposta = f"{lado.upper()}{linha.replace('.', '_').replace(',', '_')} cartões"
    aposta += f" (live {minuto.group(1)}')" if minuto else " (pré-live)" if pre else ""
    dia = hora = None
    if pre:
        dia, hora = f"{ref.year:04d}-{int(pre.group(2)):02d}-{int(pre.group(1)):02d}", pre.group(3)
    return [{"data": dia, "hora": hora, "esporte": "Futebol", "liga": liga.group(1).strip() if liga else "",
             "jogo": jogo.group(1).replace(" x ", " vs ").strip(), "aposta": aposta, "tipo": "Cartões",
             "odd": num(odd.group(1)), "stake": num(stake.group(1)) if stake else 1}]


PARSERS = {
    "Willy": lambda t, ref: parse_willy(t),
    "Javier": parse_tipstrr,
    "Cavalos": parse_tipstrr,
    "Monetos": parse_monetos,
    "LL Tips": parse_cartoes,
    "La Casa": parse_cartoes,
}


GENERICOS = [lambda t, ref: parse_willy(t), parse_tipstrr, parse_monetos, parse_cartoes]


def parse(tipster, text, ref=None):
    """Tenta o leitor do tipster; se não houver ou não reconhecer, tenta todos os formatos conhecidos."""
    from datetime import datetime
    ref = ref or datetime.now(TZ)
    fns = ([PARSERS[tipster]] if tipster in PARSERS else []) + GENERICOS
    for fn in fns:
        try:
            tips = fn(text, ref)
        except Exception as e:  # um formato estranho nunca derruba o leitor
            log(f"erro ao ler tip de {tipster}: {e}")
            tips = []
        if tips:
            return tips
    return []


# ---------------------------------------------------------------- IA (reserva)
PROMPT_IA = """Você lê mensagens de canais de tipsters de apostas esportivas e extrai as tips.
Responda SOMENTE com um JSON no formato {"tips": [...]} e nada mais.
Cada tip: {"esporte": "Futebol", "liga": "...", "jogo": "Time A vs Time B", "aposta": "...", "tipo": "...",
"odd": 1.85, "stake": 1, "data": "AAAA-MM-DD" ou null, "hora": "HH:MM" ou null}
Regras:
- Só recomendações NOVAS de aposta. Resultado (green/red/✅/❌), propaganda, link, aviso, conversa, "Live", "Atentos" => {"tips": []}.
- tipo é um destes: Gols, Handicap asiático, 1X2, Escanteios, Cartões, Cavalos, Outro.
- aposta curta: OVER2_5, UNDER3_0, HOME_AH-0,5, AWAY_AH+0,25, HOME, AWAY, DRAW, BTTS (ambas marcam),
  "UNDER8_5 cartões (live)", "Nome do cavalo (vencedor)". Se não couber nesses padrões, descreva em poucas palavras.
- odd em decimal (1.85). Se a mensagem tiver odd mínima e odd recomendada, use a recomendada.
- stake em unidades do tipster: "Stake 1/10" => 1; "2,5/5 units" => 2.5; "Entrada: 0.5 unidade" => 0.5; "1u" => 1; sem stake => 1.
- data e hora DO EVENTO no horário de Brasília, se a mensagem disser; senão null. Use a data de envio para entender "hoje"/"amanhã".
- Múltipla/dupla: uma tip só, aposta "Dupla" (ou "Múltipla (n)"), jogo com as pernas separadas por " + ", odd = odd total.
- Se for imagem de bilhete de aposta, leia jogo, mercado, linha e odd do bilhete."""


def ia_extrair(cfg, texto, ref, imagem=None):
    chave = cfg.get("claude_key")
    if not chave:
        return []
    import base64
    conteudo = []
    if imagem:
        conteudo.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(Path(imagem).read_bytes()).decode()}})
    conteudo.append({"type": "text", "text": f"Mensagem enviada em {ref:%Y-%m-%d %H:%M} (Brasília):\n\n"
                                             f"{texto or '(sem texto, só a imagem)'}"})
    corpo = {"model": cfg.get("modelo_ia", "claude-haiku-5-5"), "max_tokens": 700, "system": PROMPT_IA,
             "messages": [{"role": "user", "content": conteudo}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(corpo).encode(),
                                 headers={"content-type": "application/json", "x-api-key": chave,
                                          "anthropic-version": "2023-06-01"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode())
    except Exception as e:
        log(f"IA indisponível: {e}")
        return []
    txt = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    try:
        dados = json.loads(m.group(0)) if m else {}
    except Exception:
        return []
    tips = []
    for t in dados.get("tips", []) or []:
        try:
            odd = float(str(t.get("odd")).replace(",", "."))
        except Exception:
            continue
        if not (1.01 <= odd <= 1000) or not t.get("jogo"):
            continue
        try:
            stake = float(str(t.get("stake") or 1).replace(",", "."))
        except Exception:
            stake = 1
        tips.append({"data": t.get("data") or None, "hora": t.get("hora") or None,
                     "esporte": t.get("esporte") or "Futebol", "liga": t.get("liga") or "",
                     "jogo": str(t["jogo"]).strip(), "aposta": str(t.get("aposta") or "").strip(),
                     "tipo": t.get("tipo") or "Outro", "odd": odd, "stake": stake, "_ia": True})
    return tips


# ---------------------------------------------------------------- prints (fotos de bilhete)
def ocr_imagem(caminho):
    """Lê o texto de uma imagem com o OCR do próprio macOS (framework Vision). Devolve '' se não der."""
    try:
        import Vision
        from Foundation import NSURL
    except Exception:
        log("OCR indisponível: rode  ~/.tipbot/venv/bin/pip install pyobjc-framework-Vision")
        return ""
    url = NSURL.fileURLWithPath_(str(caminho))
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(0)  # preciso
    req.setUsesLanguageCorrection_(False)
    try:
        req.setRecognitionLanguages_(["pt-BR", "en-US"])
    except Exception:
        pass
    handler.performRequests_error_([req], None)
    linhas = []
    for obs in req.results() or []:
        cand = obs.topCandidates_(1)
        if cand and len(cand):
            linhas.append(str(cand[0].string()))
    return "\n".join(linhas)


STAKE_LEGENDA = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:unidades?|units?|un|u)\b", re.I)
PERNA = re.compile(r"^(?P<mer>.+?)\s*[·•|]\s*(?P<jogo>.+?\s(?:x|vs\.?|v)\s.+)$", re.I)
ODD_NUM = re.compile(r"(?<![\d$.,])(\d{1,3}[.,]\d{2})(?!\d)")


def parse_multipla(linhas, legenda):
    """Bilhete de múltipla (ex.: app Finta): cada perna tem título, 'Mercado · Time A x Time B' e a odd; no fim 'Odds total'.
    Vira UMA tip: jogo = os jogos separados por ' + ', odd = odd total. Devolve [] se não parecer múltipla."""
    pernas = []
    for i, l in enumerate(linhas):
        m = PERNA.match(l)
        if not m:
            continue
        titulo = next((linhas[j] for j in range(i - 1, -1, -1)
                       if not re.fullmatch(r"\d{1,3}[.,]\d{2}", linhas[j]) and not PERNA.match(linhas[j])
                       and not re.search(r"m[úu]ltipla|sele[çc]|odds?", linhas[j], re.I)), m.group("mer"))
        pernas.append((titulo.strip(), re.sub(r"\s+(x|v)\s+", " x ", m.group("jogo"), flags=re.I).strip()))
    if len(pernas) < 2:
        return []
    odds = [num(x) for l in linhas if not PERNA.match(l) and not re.search(r"R\$", l) for x in ODD_NUM.findall(l)]
    odds = [o for o in odds if 1.01 <= o <= 5000]
    if not odds:
        return []
    total = max(odds)
    resto = list(odds)
    resto.remove(total)
    prod = 1.0
    for o in resto:
        prod *= o
    confere = len(resto) >= len(pernas) and abs(prod - total) / total <= 0.03
    st = STAKE_LEGENDA.search(legenda or "")
    return [{"data": None, "hora": None, "esporte": "Futebol", "liga": "",
             "jogo": " + ".join(j for _, j in pernas),
             "aposta": f"Múltipla ({len(pernas)}): " + " + ".join(t for t, _ in pernas),
             "tipo": "Outro", "odd": total, "stake": num(st.group(1)) if st else 1,
             "_obs": "Confira: múltipla lida da foto" + ("" if confere else "; a odd total não bateu com o produto das pernas")}]


def parse_print(ocr, legenda, ref):
    """Bilhete de aposta (print da casa): 'Celta x Bournemouth / Total cartões / AO VIVO Menos de 7.5 1.72'."""
    linhas = [l.strip(" •·|") for l in ocr.splitlines() if l.strip()]
    if re.search(r"m[úu]ltipla|\d\s*sele[çc][õo]es|odds?\s*total", " ".join(linhas), re.I):
        mult = parse_multipla(linhas, legenda)
        if mult:
            return mult
    jogo = next((re.sub(r"^[^\wÀ-ÿ]+", "", l) for l in linhas
                 if re.search(r"\S\s+(x|vs\.?|v)\s+\S", l, re.I) and not re.search(r"R\$|ganha|pagamento", l, re.I)), None)
    mercado = None
    idx = 0
    for i, l in enumerate(linhas):
        m = re.search(r"(menos|mais|under|over)\s+(?:de\s+)?(\d+(?:[.,]\d)?)", l, re.I)
        if m:
            mercado, idx = m, i
            break
    if not (jogo and mercado):
        return []
    odd = None
    for l in linhas[idx:idx + 4]:
        if re.search(r"R\$|ganha|pagamento|retorno", l, re.I):
            continue
        for x in re.findall(r"(?<![\d$])(\d{1,2}[.,]\d{2,3})(?!\d)", l):
            v = num(x)
            if 1.01 <= v <= 50:
                odd = v
                break
        if odd:
            break
    if not odd:
        return []
    tudo = " ".join(linhas).lower()
    tipo = "Cartões" if "cart" in tudo else "Escanteios" if ("escanteio" in tudo or "corner" in tudo) else "Gols" if "gol" in tudo else "Outro"
    lado = "UNDER" if mercado.group(1).lower() in ("menos", "under") else "OVER"
    linha = mercado.group(2).replace(".", "_").replace(",", "_")
    sufixo = {"Cartões": " cartões", "Escanteios": " escanteios"}.get(tipo, "")
    ao_vivo = " (live)" if re.search(r"ao vivo|live", tudo) else ""
    st = STAKE_LEGENDA.search(legenda or "")
    return [{"data": None, "hora": None, "esporte": "Futebol", "liga": "",
             "jogo": re.sub(r"\s+(x|v)\s+", " vs ", jogo, flags=re.I).strip(),
             "aposta": f"{lado}{linha}{sufixo}{ao_vivo}", "tipo": tipo, "odd": odd,
             "stake": num(st.group(1)) if st else 1}]


async def ler_foto(client, msg, tipster):
    pasta = BASE / "fotos"
    pasta.mkdir(parents=True, exist_ok=True)
    quando = msg.date.replace(tzinfo=timezone.utc).astimezone(TZ)
    destino = pasta / f"{quando:%Y%m%d_%H%M}_{tipster.replace(' ', '')}_{msg.id}.jpg"
    await client.download_media(msg, file=str(destino))
    lido = await asyncio.get_running_loop().run_in_executor(None, ocr_imagem, destino)
    return destino, lido


# ---------------------------------------------------------------- tips em várias mensagens
# Alguns tipsters mandam a tip em pedaços: uma FOTO do jogo com a legenda "Race 7 pro casa"; a stake em
# outra mensagem ("1 unidade"); às vezes uma segunda aposta no mesmo jogo ("0,25 unidade no race 9").
# Regra: a ordem das mensagens manda, não o relógio (só há um limite de horas para não colar stake velha).
PEND = BASE / "pendentes.json"
RACE_RE = re.compile(r"\brace\s*(?:de\s*|to\s*)?(\d{1,2})\b", re.I)
STAKE_SOZINHA = re.compile(r"^\s*(?:stake\s*[:=]?\s*)?(\d+(?:[.,]\d+)?)\s*(?:unidades?|units?|un|u)\s*[.!]*\s*$", re.I)
STAKE_EM_TEXTO = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:unidades?|units?|un|u)\b", re.I)
LADO_RE = re.compile(r"\b(casa|mandante|home|fora|visitante|away)\b", re.I)
JANELA_STAKE_H = 6   # stake que chega depois disso não é ligada a uma tip antiga
JANELA_FOTO_H = 12   # a segunda aposta ("0,25 no race 9") usa o jogo da última foto dentro deste prazo
OBS_BASE = "Confira: odd e resultado à mão"


def ocr_caixas(caminho):
    """Como ocr_imagem, mas com a posição de cada trecho: [(texto, x, y, largura, altura)] (y de cima para baixo, 0 a 1)."""
    try:
        import Vision
        from Foundation import NSURL
    except Exception:
        log("OCR indisponível: rode  ~/.tipbot/venv/bin/pip install pyobjc-framework-Vision")
        return []
    url = NSURL.fileURLWithPath_(str(caminho))
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(0)
    req.setUsesLanguageCorrection_(False)
    try:
        req.setRecognitionLanguages_(["pt-BR", "en-US"])
    except Exception:
        pass
    handler.performRequests_error_([req], None)
    saida = []
    for obs in req.results() or []:
        cand = obs.topCandidates_(1)
        if cand and len(cand):
            b = obs.boundingBox()
            saida.append((str(cand[0].string()), float(b.origin.x), 1 - float(b.origin.y + b.size.height),
                          float(b.size.width), float(b.size.height)))
    return saida


def jogo_do_placar(caixas):
    """Foto de placar (TV ou site): 'Time A   4:2   Time B' na mesma altura. Devolve 'Time A vs Time B' ou None."""
    placar = [c for c in caixas if re.fullmatch(r"\s*\d{1,2}\s*[:\-–]\s*\d{1,2}\s*", c[0])]
    if not placar:
        return None
    p = max(placar, key=lambda c: c[4])  # o placar é o maior; o relógio (64:43) é menor
    cy = p[2] + p[4] / 2
    tol = max(p[4], 0.02) * 1.6
    ruido = re.compile(r"tempo|gols?\b|class|linha|intervalo|ao vivo|live|\d{1,2}:\d{2}|°c|\bkm\b|%", re.I)
    esq, dir_ = [], []
    for c in caixas:
        t, x, y, w, h = c
        if c == p or not re.search(r"[A-Za-zÀ-ÿ]{3}", t) or ruido.search(t):
            continue
        if abs(y + h / 2 - cy) > tol:
            continue
        nome = re.sub(r"^[^\wÀ-ÿ]+|[^\wÀ-ÿ.)]+$", "", t).strip()
        if len(nome) < 3:
            continue
        if x + w <= p[1] + p[3] * 0.2 and p[1] - (x + w) < 0.35:
            esq.append((p[1] - (x + w), nome))
        elif x >= p[1] + p[3] * 0.8 and x - (p[1] + p[3]) < 0.35:
            dir_.append((x - (p[1] + p[3]), nome))
    if not (esq and dir_):
        return None
    return f"{min(esq)[1]} vs {min(dir_)[1]}"


def ia_jogo(cfg, imagem):
    """Reserva quando o OCR não acha os times: pergunta à IA quem joga na foto."""
    chave = cfg.get("claude_key")
    if not chave:
        return None
    import base64
    corpo = {"model": cfg.get("modelo_ia", "claude-haiku-5-5"), "max_tokens": 120,
             "system": 'Na imagem há um jogo de futebol (placar de TV ou site). Responda SOMENTE com um JSON '
                       '{"casa": "Time da casa", "fora": "Time visitante"}. Se não der para ler os dois times, {}.',
             "messages": [{"role": "user", "content": [
                 {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                              "data": base64.b64encode(Path(imagem).read_bytes()).decode()}},
                 {"type": "text", "text": "Quem joga?"}]}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(corpo).encode(),
                                 headers={"content-type": "application/json", "x-api-key": chave,
                                          "anthropic-version": "2023-06-01"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode())
        txt = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
        m = re.search(r"\{.*\}", txt, re.S)
        d = json.loads(m.group(0)) if m else {}
    except Exception as e:
        log(f"IA indisponível para ler o jogo da foto: {e}")
        return None
    return f"{d['casa']} vs {d['fora']}" if d.get("casa") and d.get("fora") else None


async def ler_foto_caixas(client, msg, tipster):
    pasta = BASE / "fotos"
    pasta.mkdir(parents=True, exist_ok=True)
    quando = msg.date.replace(tzinfo=timezone.utc).astimezone(TZ)
    destino = pasta / f"{quando:%Y%m%d_%H%M}_{tipster.replace(' ', '')}_{msg.id}.jpg"
    await client.download_media(msg, file=str(destino))
    caixas = await asyncio.get_running_loop().run_in_executor(None, ocr_caixas, destino)
    return destino, caixas


def _pend():
    d = load(PEND, {})
    return d if isinstance(d, dict) else {}


def _limpar_pend(canal, agora):
    from datetime import datetime, timedelta

    def velho(iso, horas):
        try:
            return agora - datetime.fromisoformat(iso) > timedelta(hours=horas)
        except Exception:
            return True
    canal["fila"] = [e for e in canal.get("fila", []) if not velho(e.get("quando", ""), JANELA_STAKE_H)]
    if canal.get("foto") and velho(canal["foto"].get("quando", ""), JANELA_FOTO_H):
        canal.pop("foto")


def _lado(texto):
    m = LADO_RE.search(texto or "")
    if not m:
        return ""
    return "casa" if m.group(1).lower() in ("casa", "mandante", "home") else "fora"


async def tip_race(cfg, chat_id, msg, texto, quando, client, tipster):
    """Foto + legenda 'Race N ...' (ou 'X unidade no race N' sem foto, no jogo da última foto).
    Devolve (tips, texto para a aba Entrada) ou None se a mensagem não é desse formato."""
    n = RACE_RE.search(texto).group(1)
    lado = _lado(texto)
    loop = asyncio.get_running_loop()
    d = _pend()
    canal = d.setdefault(str(chat_id), {})
    _limpar_pend(canal, quando)
    ia = False
    if msg.photo:
        if client is None:
            return None
        foto, caixas = None, []
        try:
            foto, caixas = await ler_foto_caixas(client, msg, tipster)
        except Exception as e:
            log(f"erro ao ler foto de {tipster} #{msg.id}: {e}")
        jogo = jogo_do_placar(caixas) if caixas else None
        if not jogo and foto:
            jogo = await loop.run_in_executor(None, ia_jogo, cfg, foto)
            ia = bool(jogo)
        canal["foto"] = {"jogo": jogo or "(ver foto)", "quando": quando.isoformat(), "msg_id": msg.id, "ia": ia}
        save(PEND, d)
        jogo = jogo or "(ver foto)"
    else:
        f = canal.get("foto")
        if not f or not STAKE_EM_TEXTO.search(texto):
            return None  # "race 7" solto na conversa, sem foto nem stake: não é tip
        jogo, ia = f["jogo"], f.get("ia", False)
    st = STAKE_EM_TEXTO.search(texto)
    stake = num(st.group(1)) if st else 1
    base = ("Confira: não consegui ler o jogo na foto; odd e resultado à mão" if jogo == "(ver foto)" else OBS_BASE)
    obs = base if st else base + "; stake 1 até o tipster informar"
    tip = {"data": None, "hora": None, "esporte": "Futebol", "liga": "", "jogo": jogo,
           "aposta": f"Race {n}{' ' + lado if lado else ''} escanteios", "tipo": "Escanteios", "odd": None,
           "stake": stake, "_obs": obs, "_pend": {"fila": not st, "obs_base": base}}
    if ia:
        tip["_ia"] = True
    return [tip], f"{texto} [foto: {jogo}]"


def aplicar_stake(cfg, chat_id, msg, texto, quando):
    """'1 unidade' sozinha: preenche a stake da tip que ficou esperando. True se usou a mensagem."""
    import time
    m = STAKE_SOZINHA.match(texto or "")
    if not m:
        return False
    d = _pend()
    canal = d.get(str(chat_id)) or {}
    _limpar_pend(canal, quando)
    fila = canal.get("fila", [])
    if not fila:
        return False
    valor = num(m.group(1))
    rid = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
    alvo = next((e for e in fila if rid and e.get("msg_id") == rid), None)
    ambiguo = alvo is None and len(fila) > 1
    alvo = alvo or fila[0]
    obs = alvo.get("obs_base") or OBS_BASE
    if ambiguo:
        obs += "; stake colocada pela ordem das mensagens, confira"
    r = {}
    for tentativa in range(3):
        try:
            r = enviar(cfg, {"acao": "stake", "linha": alvo["linha"], "chave": alvo["chave"], "stake": valor, "obs": obs})
            break
        except Exception as e:
            log(f"falha ao gravar a stake (tentativa {tentativa + 1}): {e}")
            time.sleep(8)
    else:
        aviso(f"Não consegui gravar a stake {valor} de {alvo.get('jogo', 'uma tip')}. Preencha à mão na planilha.", "erro")
        return True
    if "gravado" not in r:
        aviso("A stake não foi gravada: o receptor do Apps Script está desatualizado (precisa da versão 6).", "erro")
    elif not r.get("gravado"):
        aviso(f"Não coloquei a stake {valor} em {alvo.get('jogo', 'uma tip')}: a linha mudou na planilha. Preencha à mão.")
    else:
        log(f"stake {valor} -> linha {alvo['linha']} ({alvo.get('jogo', '')})" + (" [pela ordem]" if ambiguo else ""))
        aviso(f"Stake {valor} colocada em {alvo.get('jogo', 'uma tip')}." + (" Veio pela ordem das mensagens: confira." if ambiguo else ""), "ok")
    fila.remove(alvo)
    canal["fila"] = fila
    d[str(chat_id)] = canal
    save(PEND, d)
    return True


def guardar_pendente(chat_id, msg_id, quando, linha, jogo, obs_base):
    d = _pend()
    canal = d.setdefault(str(chat_id), {})
    canal.setdefault("fila", []).append({"chave": f"{chat_id}:{msg_id}", "linha": linha, "msg_id": msg_id,
                                         "quando": quando.isoformat(), "jogo": jogo, "obs_base": obs_base})
    save(PEND, d)


# ---------------------------------------------------------------- google (planilha direta, sem Apps Script)
GOOGLE = BASE / "google.json"
ESCOPO = ["https://www.googleapis.com/auth/drive.file"]  # só os arquivos que este app criar
API = "https://sheets.googleapis.com/v4/spreadsheets"
_sessao = None


def google_login(client_config):
    """Abre o navegador para a pessoa entrar na conta Google e autorizar. Guarda a permissão em ~/.tipbot."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_config(client_config, ESCOPO)
    creds = flow.run_local_server(
        port=0, prompt="consent", open_browser=True,
        authorization_prompt_message="   Abrindo o navegador... se não abrir, copie este link: {url}",
        success_message="Pronto! Pode fechar esta aba e voltar para a janela do Leitor de Tips.")
    GOOGLE.write_text(creds.to_json())
    os.chmod(GOOGLE, 0o600)
    global _sessao
    _sessao = None


def sessao():
    global _sessao
    if _sessao is None:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import AuthorizedSession
        creds = Credentials.from_authorized_user_info(json.loads(GOOGLE.read_text()), ESCOPO)
        _sessao = AuthorizedSession(creds)
    return _sessao


def g(metodo, url, **kw):
    import time
    import requests
    global _sessao
    r, erro = None, None
    for espera in (0, 5, 15, 40, 70):
        time.sleep(espera)
        try:
            r = sessao().request(metodo, url, timeout=60, **kw)
        except (requests.ConnectionError, requests.Timeout) as e:
            # conexão parada há muito tempo cai ("Remote end closed connection"): abre outra e tenta de novo
            erro, r, _sessao = e, None, None
            continue
        if r.status_code not in (429, 500, 502, 503):
            break
    if r is None:
        raise RuntimeError(f"sem conexão com o Google: {erro}")
    if r.status_code >= 400:
        raise RuntimeError(f"Google {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else {}


def criar_planilha(receita, titulo=None, progresso=None):
    """Monta a planilha inteira a partir de modelo.json. Devolve o id."""
    corpo = {"properties": {"title": titulo or receita["titulo"], "locale": "pt_BR", "timeZone": "America/Sao_Paulo"}}
    sid = g("POST", API, json=corpo)["spreadsheetId"]
    total = len(receita["steps"])
    for i, passo in enumerate(receita["steps"], 1):
        print(f"   montando a planilha... {i}/{total}", end="\r", flush=True)
        if progresso:
            progresso(i, total)
        if passo:
            g("POST", f"{API}/{sid}:batchUpdate", json={"requests": passo})
    print()
    return sid


def link_planilha(sid):
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit"


def _valores(sid, faixa):
    from urllib.parse import quote
    return g("GET", f"{API}/{sid}/values/{quote(faixa)}").get("values", [])


def _escrever(sid, faixa, linhas):
    from urllib.parse import quote
    g("PUT", f"{API}/{sid}/values/{quote(faixa)}", params={"valueInputOption": "RAW"}, json={"values": linhas})


def _serial(dt):
    """data/hora -> número de série da planilha (dias desde 30/12/1899, hora local)."""
    from datetime import datetime
    base = datetime(1899, 12, 30)
    local = dt.astimezone(TZ).replace(tzinfo=None) if dt.tzinfo else dt
    return (local - base).total_seconds() / 86400


def gravar_direto(cfg, data):
    """Faz na planilha o mesmo que o receptor do Apps Script fazia."""
    from datetime import datetime
    sid = cfg["sheet_id"]
    if data.get("acao") == "tipsters":
        return gravar_tipsters(sid, data.get("nomes", []))
    if data.get("acao") == "stake":  # a stake chegou depois da tip: só preenche se a linha ainda for a mesma
        linha = int(data["linha"])
        z = _valores(sid, f"Apostas!Z{linha}")
        if not z or not z[0] or z[0][0] != data["chave"]:
            return {"ok": True, "gravado": False, "status": "linha mudou"}
        _escrever(sid, f"Apostas!J{linha}", [[data["stake"]]])
        if data.get("obs") is not None:
            _escrever(sid, f"Apostas!AA{linha}", [[data["obs"]]])
        return {"ok": True, "gravado": True}
    chave = f"{data['chat_id']}:{data['msg_id']}"
    ids = [r[0] for r in _valores(sid, "Entrada!D2:D") if r]
    if chave in ids:
        return {"ok": True, "status": "repetida, ignorada"}
    status = "Formato não reconhecido"
    t = data.get("tip")
    if t:
        col_a = _valores(sid, "Apostas!A2:A")
        ultima = 1
        for j in range(len(col_a) - 1, -1, -1):
            if col_a[j] and col_a[j][0] != "":
                ultima = j + 2
                break
        linha = ultima + 1
        dia = _serial(datetime.strptime(t["data"], "%Y-%m-%d"))
        _escrever(sid, f"Apostas!A{linha}:J{linha}", [[
            int(dia), t.get("hora") or "", data["tipster"], t.get("esporte") or "", t.get("liga") or "",
            t.get("jogo") or "", t.get("aposta") or "", t.get("tipo") or "", t.get("odd") or "", t.get("stake") or 1]])
        origem = data.get("origem") or "Telegram"
        ia = "IA" in origem
        _escrever(sid, f"Apostas!Y{linha}:AA{linha}", [[origem, chave, data.get("obs") or ("Lida pela IA: confira" if ia else "")]])
        status = f"Lançada em Apostas, linha {linha}" + (" (IA)" if ia else "")
    recebida = _serial(datetime.fromisoformat(data["date"]))
    entrada = _valores(sid, "Entrada!A2:A")
    prox = len(entrada) + 2
    _escrever(sid, f"Entrada!A{prox}:F{prox}", [[recebida, data.get("chat", ""), data.get("tipster", ""), chave,
                                                 data.get("text", ""), status]])
    return {"ok": True, "status": status}


def ajustar_linhas(sid):
    """Mostra uma linha por tipster no Painel (ativos) e na Métricas (todos com nome); esconde o resto.
    Mesma regra do ajustarLinhas() do receptor."""
    abas = {s["properties"]["title"]: s["properties"]["sheetId"]
            for s in g("GET", f"{API}/{sid}", params={"fields": "sheets.properties(sheetId,title)"}).get("sheets", [])}
    p, m = abas.get("Painel"), abas.get("Métricas")
    if p is None or m is None:
        return {"ok": False, "erro": "abas não encontradas"}
    v = _valores(sid, "Tipsters!B6:D15")
    v = [list(r) + ["", "", ""] for r in v] + [["", "", ""]] * (10 - len(v))
    tem = [str(r[0]).strip() != "" for r in v[:10]]
    ativos = sum(1 for r in v[:10] if str(r[0]).strip() and r[2] != "Inativo")

    def linha(aba, i, mostrar, n=1):  # i = número da linha (1 = primeira)
        return {"updateDimensionProperties": {"range": {"sheetId": aba, "dimension": "ROWS", "startIndex": i - 1, "endIndex": i - 1 + n},
                                              "properties": {"hiddenByUser": not mostrar}, "fields": "hiddenByUser"}}
    req = [linha(p, 8 + k, k < ativos) for k in range(10)]
    for k in range(10):
        req += [linha(m, 6 + k, tem[k]), linha(m, 33 + k, tem[k]), linha(m, 47 + 2 * k, tem[k], 2)]
    req += [linha(m, 16, True), linha(m, 43, True)]
    g("POST", f"{API}/{sid}:batchUpdate", json={"requests": req})
    return {"ok": True, "tipsters": sum(tem), "ativos": ativos}


def gravar_tipsters(sid, nomes):
    atuais = [(r[0].strip() if r else "") for r in _valores(sid, "Tipsters!B6:B15")]
    atuais += [""] * (10 - len(atuais))
    exemplo = re.compile(r"^Tipster \d+$")
    novos = [n.strip() for n in nomes if n.strip() and n.strip() not in atuais]
    feitos = []
    for i in range(10):
        if novos and (atuais[i] == "" or exemplo.match(atuais[i])):
            atuais[i] = novos.pop(0)
            feitos.append(atuais[i])
    atuais = ["" if exemplo.match(a) else a for a in atuais]
    _escrever(sid, "Tipsters!B6:B15", [[a] for a in atuais])
    try:
        ajustar_linhas(sid)
    except Exception as e:
        log(f"não consegui ajustar as linhas dos tipsters: {e}")
    return {"ok": True, "status": "tipsters gravados", "novos": feitos, "sobraram": novos}


# ---------------------------------------------------------------- resultados automáticos
# Placar final pela ESPN (grátis, sem chave). Só futebol, só gols / 1X2 / handicap asiático.
# Cartões, escanteios, outros esportes e jogos que o leitor não acha ficam para marcar à mão.
# Nunca sobrescreve um resultado já preenchido e sempre deixa "confira" em Obs.
ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard"
_placares = {}
RUIDO = {"fc", "cf", "sc", "ac", "afc", "cd", "ud", "sd", "rc", "rcd", "ca", "club", "de", "del", "la", "the",
         "fk", "sk", "if", "bk", "kv", "kvc", "as", "ss", "us", "sv", "vfb", "vfl", "tsg", "calcio", "cp", "ec", "se"}
TIMES_GENERICOS = {"real", "sporting", "atletico", "united", "city", "inter", "athletic", "dynamo", "dinamo",
             "olympique", "racing", "union", "deportivo", "independiente", "universidad", "nacional", "b"}
LIQUIDA = {("W",): "Green", ("L",): "Red", ("P",): "Push", ("W", "W"): "Green", ("P", "W"): "Meio green",
           ("P", "P"): "Push", ("L", "P"): "Meio red", ("L", "L"): "Red"}


def _sem_acento(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def _norm_time(s):
    s = _sem_acento(s).lower().replace(".", " ")
    s = re.sub(r"\b(ii|2)\b", "b", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    toks = [t for t in s.split() if t not in RUIDO]
    return " ".join(toks) or s.strip()


def _parecido(a, b):
    """0 a 1: quanto dois nomes de time parecem o mesmo time."""
    from difflib import SequenceMatcher
    a, b = _norm_time(a), _norm_time(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    peq, gde = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if peq <= gde and (peq - TIMES_GENERICOS):
        return 0.92  # "valladolid" x "real valladolid"
    casam = sum(1 for t in peq if any(u.startswith(t) or t.startswith(u) for u in gde if min(len(t), len(u)) >= 3))
    return max(SequenceMatcher(None, a, b).ratio(), 0.85 * casam / len(peq))


def _eventos(dia):
    """Jogos de futebol de um dia na ESPN (guarda por 20 min)."""
    import time
    k = dia.strftime("%Y%m%d")
    guardado = _placares.get(k)
    if guardado and time.time() - guardado[0] < 1200:
        return guardado[1]
    req = urllib.request.Request(f"{ESPN}?dates={k}&limit=1000", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        dados = json.loads(r.read().decode())
    evs = []
    for e in dados.get("events", []):
        try:
            c = e["competitions"][0]
            casa = next(x for x in c["competitors"] if x["homeAway"] == "home")
            fora = next(x for x in c["competitors"] if x["homeAway"] == "away")
            nomes = lambda t: {t.get(c) for c in ("displayName", "shortDisplayName", "name") if t.get(c)}
            evs.append({"id": e.get("id"), "quando": e["date"], "status": c["status"]["type"]["name"],
                        "acabou": bool(c["status"]["type"].get("completed")),
                        "casa": casa["team"]["displayName"], "fora": fora["team"]["displayName"],
                        "nomes_casa": nomes(casa["team"]), "nomes_fora": nomes(fora["team"]),
                        "gc": casa.get("score"), "gf": fora.get("score")})
        except (KeyError, StopIteration, IndexError, TypeError):
            continue
    _placares[k] = (time.time(), evs)
    return evs


def achar_jogo(casa, fora, chegada, tem_hora=True):
    """Procura o jogo pelos dois times. `chegada` é quando a tip chegou: o jogo tem que começar
    entre 4 h antes (tip ao vivo) e 4 dias depois. Devolve None se não achar ou se houver dúvida."""
    from datetime import datetime, timedelta
    if not tem_hora:
        chegada = chegada.replace(hour=0, minute=0)
    vistos, cand = set(), []
    for d in range(-1, 5):
        for ev in _eventos((chegada + timedelta(days=d)).date()):
            if ev["id"] in vistos:
                continue
            vistos.add(ev["id"])
            quando = datetime.fromisoformat(ev["quando"].replace("Z", "+00:00")).astimezone(TZ)
            if not (chegada - timedelta(hours=4) <= quando <= chegada + timedelta(days=4)):
                continue
            pc = max(_parecido(casa, n) for n in ev["nomes_casa"])
            pf = max(_parecido(fora, n) for n in ev["nomes_fora"])
            if min(pc, pf) >= 0.55 and (pc + pf) / 2 >= 0.7:
                cand.append(((pc + pf) / 2, ev))
    if not cand:
        return None
    cand.sort(key=lambda x: -x[0])
    if len(cand) > 1 and cand[0][0] - cand[1][0] < 0.05:
        return None  # dois jogos parecidos: deixa para a pessoa
    return cand[0][1]


def _linhas(valor):
    """Linha asiática: 0,25 vira metade em 0 e metade em 0,5."""
    q = round(float(valor) * 4)
    return [(q - 1) / 4, (q + 1) / 4] if q % 2 else [q / 4]


def liquidar(aposta, tipo, gc, gf):
    """Green / Meio green / Push / Meio red / Red, ou None se não sei calcular este mercado."""
    t = _sem_acento(tipo).lower()
    if t and not any(x in t for x in ("gol", "1x2", "handicap", "resultado")):
        return None  # cartões, escanteios etc.
    a = _sem_acento(aposta).upper().replace(",", ".").replace(" ", "")
    lado = lambda x: "W" if x > 1e-9 else ("L" if x < -1e-9 else "P")
    m = re.fullmatch(r"(OVER|UNDER|MAIS|MENOS)(\d+)(?:[_.](\d+))?(?:GOLS?)?", a)
    if m:
        linha = float(m.group(2) + "." + (m.group(3) or "0"))
        total = gc + gf
        res = [lado(total - l) if m.group(1) in ("OVER", "MAIS") else lado(l - total) for l in _linhas(linha)]
        return LIQUIDA[tuple(sorted(res))]
    m = re.fullmatch(r"(HOME|AWAY|CASA|FORA)(?:/|_)?AH([+-]?\d+(?:\.\d+)?)", a)
    if m:
        dif = (gc - gf) if m.group(1) in ("HOME", "CASA") else (gf - gc)
        res = [lado(dif + l) for l in _linhas(m.group(2))]
        return LIQUIDA[tuple(sorted(res))]
    if a in ("HOME", "AWAY", "DRAW", "CASA", "FORA", "EMPATE", "1", "2", "X"):
        quem = "HOME" if gc > gf else ("AWAY" if gf > gc else "DRAW")
        alvo = {"CASA": "HOME", "1": "HOME", "FORA": "AWAY", "2": "AWAY", "EMPATE": "DRAW", "X": "DRAW"}.get(a, a)
        return "Green" if quem == alvo else "Red"
    return None


def _data_hora(data, hora):
    from datetime import datetime, timedelta
    data = (data or "").strip()
    try:
        if re.fullmatch(r"\d+([.,]\d+)?", data):  # número de série da planilha
            d = datetime(1899, 12, 30) + timedelta(days=float(data.replace(",", ".")))
        else:
            d = datetime.strptime(data[:10], "%d/%m/%Y")
    except ValueError:
        return None, False
    m = re.match(r"(\d{1,2}):(\d{2})", (hora or "").strip())
    if m:
        return d.replace(hour=int(m.group(1)), minute=int(m.group(2)), tzinfo=TZ), True
    return d.replace(hour=12, tzinfo=TZ), False


def _linhas_apostas(cfg):
    if cfg.get("sheet_id"):
        return _valores(cfg["sheet_id"], "Apostas!A2:AA")
    r = enviar(cfg, {"acao": "pendentes"})
    if "linhas" not in r:
        log("resultados automáticos desligados: o receptor da planilha é antigo. Cole o receptor v4 no Apps Script.")
        cfg["resultados"] = False
        return []
    return r["linhas"]


def _marcar(cfg, linha, jogo, aposta, resultado, obs):
    """Grava o resultado conferindo antes se a linha ainda é a mesma aposta (a pessoa pode ter ordenado a aba)."""
    if cfg.get("sheet_id"):
        sid = cfg["sheet_id"]
        atual = (_valores(sid, f"Apostas!A{linha}:AA{linha}") or [[]])[0]
        atual += [""] * (27 - len(atual))
        if atual[5] != jogo or atual[6] != aposta or atual[10].strip():
            return False
        _escrever(sid, f"Apostas!K{linha}", [[resultado]])
        _escrever(sid, f"Apostas!AA{linha}", [[obs]])
        return True
    r = enviar(cfg, {"acao": "resultado", "linha": linha, "jogo": jogo, "aposta": aposta,
                     "resultado": resultado, "obs": obs})
    return bool(r.get("ok") and r.get("gravado"))


def conferir_resultados(cfg, mostrar=False):
    """Procura o placar das apostas sem resultado que chegaram nos últimos 6 dias. Devolve quantas marcou."""
    from datetime import datetime, timedelta
    agora = datetime.now(TZ)
    feitos = esperando = 0
    for i, r in enumerate(_linhas_apostas(cfg), start=2):
        r = list(r) + [""] * (27 - len(r))
        data, hora, esporte, jogo, aposta, tipo, res, obs = (str(r[k]) for k in (0, 1, 3, 5, 6, 7, 10, 26))
        if res.strip() or not aposta.strip() or not jogo.strip():
            continue
        if esporte.strip() and _sem_acento(esporte).strip().lower() != "futebol":
            continue
        inicio, tem_hora = _data_hora(data, hora)
        if not inicio or agora - inicio > timedelta(days=6) or inicio > agora + timedelta(days=1):
            continue  # Data é a chegada da tip: só procura as dos últimos 6 dias
        times = re.split(r"\s+(?:vs\.?|v|x|×|-)\s+", jogo.strip(), maxsplit=1, flags=re.I)
        if len(times) != 2:
            continue
        if liquidar(aposta, tipo, 0, 0) is None:
            continue  # mercado que eu não sei calcular: nem procura o jogo
        try:
            ev = achar_jogo(times[0], times[1], inicio, tem_hora)
        except Exception as e:
            log(f"resultados: não consegui falar com a ESPN: {e}")
            STATUS["placares"] = {"ok": False, "quando": _agora_txt(), "erro": str(e)[:200], "esperando": esperando}
            return feitos
        if not ev:
            if mostrar:
                print(f"   linha {i}: não achei {jogo}")
            continue
        if not ev["acabou"]:
            if datetime.fromisoformat(ev["quando"].replace("Z", "+00:00")) < agora - timedelta(hours=2):
                esperando += 1  # já devia ter acabado e a ESPN ainda não deu o placar
            continue
        if ev["status"] != "STATUS_FULL_TIME":
            continue  # prorrogação/pênaltis/abandono: aposta vale pelos 90 min, fica para a pessoa
        try:
            gc, gf = int(ev["gc"]), int(ev["gf"])
        except (TypeError, ValueError):
            continue
        resultado = liquidar(aposta, tipo, gc, gf)
        nota = f"Resultado automático: {ev['casa']} {gc}-{gf} {ev['fora']}, confira"
        nova_obs = f"{obs} · {nota}" if obs.strip() else nota
        if _marcar(cfg, i, jogo, aposta, resultado, nova_obs):
            feitos += 1
            log(f"resultado: linha {i} {jogo} {aposta} -> {resultado} ({gc}-{gf})")
            registrar({"tipo": "resultado", "tipster": str(r[2]), "jogo": jogo, "aposta": aposta,
                       "situacao": f"{resultado} automático", "placar": f"{gc}-{gf}"})
            if mostrar:
                print(f"   linha {i}: {jogo} | {aposta} -> {resultado} ({ev['casa']} {gc}-{gf} {ev['fora']})")
    STATUS["placares"] = {"ok": True, "quando": _agora_txt(), "esperando": esperando}
    return feitos


# ---------------------------------------------------------------- painel no navegador
# Uma página que só abre neste computador (127.0.0.1) e pede um código secreto guardado em ~/.tipbot.
# Mostra o que o leitor está fazendo e deixa escolher os canais sem Terminal.
import threading

VERSAO = "8"
STATUS = {}
PAINEL = {}
ATIVIDADE = BASE / "atividade.json"
PAINEL_CFG = BASE / "painel.json"
_trava_atividade = threading.Lock()
_atividade = None
TCOL = ["#2980B8", "#C0392B", "#159F85", "#D68910", "#8E44AC", "#D71B5F", "#17A589", "#A04000", "#5D6D7E", "#B7950B"]
DIAS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]


def _agora_txt():
    from datetime import datetime
    return datetime.now(TZ).isoformat(timespec="seconds")


def _carregar_atividade():
    global _atividade
    if _atividade is None:
        dados = load(ATIVIDADE, [])
        _atividade = dados if isinstance(dados, list) else []
    return _atividade


def registrar(evento):
    """Guarda um acontecimento para o painel (as últimas 300)."""
    from datetime import datetime
    evento = dict(evento, quando=evento.get("quando") or datetime.now(TZ).isoformat(timespec="seconds"))
    with _trava_atividade:
        lista = _carregar_atividade()
        lista.append(evento)
        del lista[:-300]
        try:
            tmp = ATIVIDADE.with_suffix(".tmp")
            tmp.write_text(json.dumps(lista, ensure_ascii=False))
            os.replace(tmp, ATIVIDADE)
        except OSError:
            pass


def aviso(texto, nivel="atencao"):
    registrar({"tipo": "aviso", "nivel": nivel, "texto": texto})


def registrar_tip(payload, status):
    if "repetida" in status:
        return
    tip = payload.get("tip")
    hora = (payload.get("date") or "")[11:16]
    if tip:
        ia = "(IA)" in status or "IA" in (payload.get("origem") or "")
        registrar({"tipo": "tip", "quando": payload.get("date"), "hora": hora, "tipster": payload.get("tipster", ""),
                   "jogo": tip.get("jogo") or "", "aposta": tip.get("aposta") or "",
                   "odd": tip.get("odd") or "",
                   "situacao": "Confira (lida pela IA)" if ia else "Confira (sem odd)" if not tip.get("odd") else "Lançada"})
    else:
        texto = re.sub(r"\s+", " ", payload.get("text") or "").strip()
        if len(texto) >= 40:
            aviso(f"{payload.get('tipster', '')}, {hora}: mensagem não reconhecida como tip: “{texto[:70]}…”")


def _cores(cfg):
    nomes = []
    for n in cfg.get("canais", {}).values():
        if n not in nomes:
            nomes.append(n)
    return {n: TCOL[i % len(TCOL)] for i, n in enumerate(nomes)}


def estado_painel():
    from datetime import datetime
    cfg = PAINEL.get("cfg") or load(CONFIG, {})
    agora = datetime.now(TZ)
    hoje = agora.strftime("%Y-%m-%d")
    with _trava_atividade:
        lista = list(_carregar_atividade())
    cores = _cores(cfg)
    tips = [e for e in lista if e.get("tipo") in ("tip", "resultado")]
    de_hoje = [e for e in tips if str(e.get("quando", "")).startswith(hoje)]
    tips_hoje = [e for e in de_hoje if e["tipo"] == "tip"]
    conferir = [e for e in tips_hoje if e.get("situacao") != "Lançada"]
    ultima = tips_hoje[-1] if tips_hoje else None
    por_tipster = {}
    for e in tips_hoje:
        por_tipster[e.get("tipster")] = por_tipster.get(e.get("tipster"), 0) + 1
    client = PAINEL.get("client")
    try:
        telegram = bool(client and client.is_connected())
    except Exception:
        telegram = False
    nomes_vistos, canais = set(), []
    for cid, nome in cfg.get("canais", {}).items():
        if nome in nomes_vistos:
            continue
        nomes_vistos.add(nome)
        canais.append({"nome": nome, "cor": cores.get(nome, "#5D6D7E"), "tips_hoje": por_tipster.get(nome, 0)})
    planilha = cfg.get("planilha_url") or (link_planilha(cfg["sheet_id"]) if cfg.get("sheet_id") else "")
    return {
        "versao": VERSAO,
        "hoje": f"{DIAS[agora.weekday()]}, {agora.day} de {MESES[agora.month - 1]}",
        "rodando": bool(PAINEL.get("loop")),
        "canais_ligados": len(cfg.get("canais", {})),
        "stats": {"tips_hoje": len(tips_hoje), "lancadas": len(tips_hoje) - len(conferir), "conferir": len(conferir),
                  "ultima": ultima, "resultados_hoje": sum(1 for e in de_hoje if e["tipo"] == "resultado"),
                  "proxima": STATUS.get("proxima_conferencia", "")},
        "conexoes": {"telegram": telegram, "planilha": STATUS.get("planilha"), "placares": STATUS.get("placares"),
                     "resultados_ligado": cfg.get("resultados", True)},
        "conferindo": bool(STATUS.get("conferindo")),
        "tips": [dict(e, cor=cores.get(e.get("tipster"), "#5D6D7E")) for e in reversed(tips[-40:])],
        "canais": canais,
        "avisos": [e for e in reversed(lista) if e.get("tipo") == "aviso"][:8],
        "planilha_url": planilha,
        "atualizacao": {k: (STATUS.get("atualizacao") or {}).get(k) for k in ("versao", "notas")} if STATUS.get("atualizacao") else None,
        "atualizacao_ok": bool(_url_atualizacao(cfg)),
        "atualizacao_erro": STATUS.get("atualizacao_erro"),
    }


async def listar_dialogos():
    client = PAINEL["client"]
    saida = []
    async for d in client.iter_dialogs(limit=400):
        if not (d.is_channel or d.is_group):
            continue
        saida.append({"id": str(d.id), "nome": d.name or str(d.id),
                      "transmissao": bool(getattr(d.entity, "broadcast", False)),
                      "ultima": d.date.astimezone(TZ).isoformat(timespec="minutes") if d.date else ""})
    saida.sort(key=lambda x: (not x["transmissao"]))
    return saida


def salvar_canais(novos):
    cfg = PAINEL["cfg"]
    limpos = {}
    for cid, nome in (novos or {}).items():
        cid, nome = str(cid).strip(), re.sub(r"\s+", " ", str(nome)).strip()[:40]
        if re.fullmatch(r"-?\d{1,20}", cid) and nome:
            limpos[cid] = nome
    if not limpos:
        return {"ok": False, "erro": "Escolha pelo menos um canal."}
    cfg["canais"] = limpos  # troca inteiro: a escuta e a busca já leem daqui
    save(CONFIG, cfg)
    nomes = sorted(set(limpos.values()))
    aviso(f"Canais salvos: {', '.join(nomes)}.", "ok")
    try:
        enviar(cfg, {"acao": "tipsters", "nomes": nomes})
    except Exception as e:
        aviso(f"Canais salvos, mas não consegui escrever os nomes na aba Tipsters: {e}", "erro")
    return {"ok": True, "nomes": nomes}


def conferir_agora():
    if STATUS.get("conferindo"):
        return {"ok": True, "status": "já está conferindo"}
    cfg = PAINEL["cfg"]

    def trabalho():
        STATUS["conferindo"] = True
        try:
            n = conferir_resultados(cfg)
            esp = (STATUS.get("placares") or {}).get("esperando", 0)
            aviso(f"Conferência feita: {n} resultado(s) marcado(s)." +
                  (f" {esp} jogo(s) ainda sem placar final na ESPN." if esp else ""), "ok")
        except Exception as e:
            aviso(f"Não consegui conferir os resultados: {e}", "erro")
        finally:
            STATUS["conferindo"] = False

    threading.Thread(target=trabalho, daemon=True).start()
    return {"ok": True, "status": "conferindo"}


def reiniciar_leitor():
    import time

    def sair():
        time.sleep(1)
        os._exit(0)  # o macOS liga de novo sozinho (KeepAlive)

    aviso("Reiniciando o leitor…", "ok")
    threading.Thread(target=sair, daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------------------- assinatura (Ed25519 em Python puro, RFC 8032)
# Sem biblioteca nenhuma: serve para conferir que a atualização foi assinada por quem tem a chave privada.
_Q = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _Q - 2, _Q) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _recuperar_x(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _Q - 2, _Q)
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = x * _I % _Q
    return _Q - x if x % 2 != 0 else x


_BY = 4 * pow(5, _Q - 2, _Q) % _Q
_B = (_recuperar_x(_BY) % _Q, _BY)


def _somar(P, R):
    x1, y1 = P
    x2, y2 = R
    t = _D * x1 * x2 * y1 * y2
    return ((x1 * y2 + x2 * y1) * pow(1 + t, _Q - 2, _Q) % _Q, (y1 * y2 + x1 * x2) * pow(1 - t, _Q - 2, _Q) % _Q)


def _multiplicar(P, e):
    r = (0, 1)
    while e:
        if e & 1:
            r = _somar(r, P)
        P = _somar(P, P)
        e >>= 1
    return r


def _codificar(P):
    return (P[1] | ((P[0] & 1) << 255)).to_bytes(32, "little")


def _decodificar(s):
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    x = _recuperar_x(y)
    if (x & 1) != (s[31] >> 7):
        x = _Q - x
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _Q != 0:
        raise ValueError("ponto inválido")
    return (x, y)


def _h(m):
    import hashlib
    return int.from_bytes(hashlib.sha512(m).digest(), "little")


def ed25519_publica(semente):
    import hashlib
    h = hashlib.sha512(semente).digest()
    a = (int.from_bytes(h[:32], "little") & ((1 << 254) - 8)) | (1 << 254)
    return _codificar(_multiplicar(_B, a))


def ed25519_assinar(semente, msg):
    import hashlib
    h = hashlib.sha512(semente).digest()
    a = (int.from_bytes(h[:32], "little") & ((1 << 254) - 8)) | (1 << 254)
    pk = _codificar(_multiplicar(_B, a))
    r = _h(h[32:] + msg) % _L
    R = _codificar(_multiplicar(_B, r))
    S = (r + _h(R + pk + msg) * a) % _L
    return R + S.to_bytes(32, "little")


def ed25519_confere(publica, msg, assinatura):
    try:
        if len(publica) != 32 or len(assinatura) != 64:
            return False
        R, A = _decodificar(assinatura[:32]), _decodificar(publica)
        S = int.from_bytes(assinatura[32:], "little")
        if S >= _L:
            return False
        h = _h(assinatura[:32] + publica + msg) % _L
        return _multiplicar(_B, S) == _somar(R, _multiplicar(A, h))
    except Exception:
        return False


# ---------------------------------------------------------------- atualização pelo painel
# O painel olha um arquivo (latest.json) num endereço fixo do GitHub. Se tiver versão maior, mostra um botão.
# Ao clicar: baixa o tipbot.py, confere o SHA-256 e a ASSINATURA DIGITAL de quem publica (chave pública abaixo),
# testa se o programa novo abre, guarda o antigo e reinicia. Nunca atualiza sozinho e nunca instala sem assinatura.
CHAVE_PUBLICA = "c405596c9ba368b08b16c313e7540699c4fa6ebad7b6991106a8fc433c455450"
ATUALIZACAO_URL = "https://raw.githubusercontent.com/pedrofbarros88kr/leitor-de-tips/main/"
PROGRAMA = Path(__file__).resolve()


def _tupla(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v)))


def _url_atualizacao(cfg):
    u = str(cfg.get("atualizacao_url") or ATUALIZACAO_URL or "").strip()
    if not u or u.startswith("__") or CHAVE_PUBLICA.startswith("__"):
        return ""
    return u.rstrip("/") + "/"


def _baixar(url, limite=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": "leitor-de-tips", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=25) as r:
        dados = r.read(limite + 1)
    if len(dados) > limite:
        raise ValueError("arquivo grande demais")
    return dados


def _assinatura_vale(versao, sha, assinatura_hex):
    try:
        return ed25519_confere(bytes.fromhex(CHAVE_PUBLICA), f"tipbot-update|{versao}|{sha}".encode(),
                               bytes.fromhex(assinatura_hex))
    except Exception:
        return False


def procurar_atualizacao(cfg):
    import time
    base = _url_atualizacao(cfg)
    if not base:
        return {"ok": False, "erro": "As atualizações pelo painel não estão configuradas neste leitor."}
    try:
        m = json.loads(_baixar(f"{base}latest.json?t={int(time.time())}").decode())
        versao, sha, ass = str(m["versao"]), str(m["sha256"]).lower(), str(m["assinatura"]).lower()
        if not (re.fullmatch(r"\d+(\.\d+)*", versao) and re.fullmatch(r"[0-9a-f]{64}", sha) and re.fullmatch(r"[0-9a-f]{128}", ass)):
            raise ValueError("latest.json fora do formato")
    except Exception as e:
        STATUS["atualizacao_erro"] = f"Não consegui consultar as atualizações: {str(e)[:120]}"
        return {"ok": False, "erro": STATUS["atualizacao_erro"]}
    STATUS["atualizacao_checada"] = _agora_txt()
    if not _assinatura_vale(versao, sha, ass):
        STATUS["atualizacao"] = None
        aviso("O arquivo de atualização do GitHub tem assinatura inválida. Não vou instalar. Avise quem te passou o leitor.", "erro")
        return {"ok": False, "erro": "Assinatura inválida: atualização recusada."}
    STATUS.pop("atualizacao_erro", None)
    if _tupla(versao) > _tupla(VERSAO):
        antes = (STATUS.get("atualizacao") or {}).get("versao")
        notas = re.sub(r"\s+", " ", str(m.get("notas") or "")).strip()[:300]
        STATUS["atualizacao"] = {"versao": versao, "notas": notas, "sha256": sha, "assinatura": ass}
        if antes != versao:
            aviso(f"Tem uma versão nova do leitor: {versao}. Clique em “Atualizar agora” no topo do painel.", "atencao")
        return {"ok": True, "nova": True, "versao": versao}
    STATUS["atualizacao"] = None
    return {"ok": True, "nova": False}


def instalar_atualizacao(cfg):
    import hashlib
    import time
    a = STATUS.get("atualizacao")
    if not a:
        r = procurar_atualizacao(cfg)
        a = STATUS.get("atualizacao")
        if not a:
            return {"ok": False, "erro": r.get("erro") or "Não há versão nova."}
    if PROGRAMA.parent != BASE:
        return {"ok": False, "erro": "Este programa não é o que está instalado em ~/.tipbot. Atualize pelo instalador."}
    try:
        dados = _baixar(f"{_url_atualizacao(cfg)}tipbot.py?t={int(time.time())}")
    except Exception as e:
        return {"ok": False, "erro": f"Não consegui baixar: {str(e)[:120]}"}
    sha = hashlib.sha256(dados).hexdigest()
    if sha != a["sha256"]:
        return {"ok": False, "erro": "O arquivo baixado não confere com o anunciado (o GitHub pode estar atualizando). Tente de novo em alguns minutos."}
    if not _assinatura_vale(a["versao"], sha, a["assinatura"]):
        return {"ok": False, "erro": "Assinatura inválida: atualização recusada."}
    try:
        src = dados.decode("utf-8")
        compile(src, "tipbot.py", "exec")
    except Exception as e:
        return {"ok": False, "erro": f"O arquivo novo está com defeito: {str(e)[:100]}"}
    if not re.search(rf'^VERSAO = "{re.escape(a["versao"])}"$', src, re.M):
        return {"ok": False, "erro": "A versão dentro do arquivo não bate com a anunciada."}
    novo = BASE / "tipbot.novo.py"
    novo.write_bytes(dados)
    try:  # o programa novo precisa abrir e dizer a própria versão antes de trocar
        r = subprocess.run([sys.executable, str(novo), "versao"], capture_output=True, text=True, timeout=30)
        ok = r.returncode == 0 and r.stdout.strip() == a["versao"]
    except Exception:
        ok = False
    if not ok:
        novo.unlink(missing_ok=True)
        return {"ok": False, "erro": "O programa novo não abriu num teste. Mantive a versão atual."}
    shutil.copy2(PROGRAMA, BASE / "tipbot.anterior.py")
    os.replace(novo, PROGRAMA)
    STATUS["atualizacao"] = None
    aviso(f"Atualizado da versão {VERSAO} para {a['versao']}. O leitor está reiniciando.", "ok")
    log(f"atualizado {VERSAO} -> {a['versao']}")
    reiniciar_leitor()
    return {"ok": True, "versao": a["versao"]}


def voltar_versao():
    """Volta para o programa guardado antes da última atualização."""
    ant = BASE / "tipbot.anterior.py"
    if not ant.exists():
        print("Não há versão anterior guardada.")
        return
    shutil.copy2(ant, PROGRAMA)
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    print("Voltei para a versão anterior e reiniciei o leitor.")


def guardar_link_planilha(url):
    url = str(url or "").strip()
    if not re.match(r"^https://docs\.google\.com/spreadsheets/d/[\w-]+", url):
        return {"ok": False, "erro": "Cole o link da planilha do Google (começa com https://docs.google.com/spreadsheets/d/)."}
    cfg = PAINEL["cfg"]
    cfg["planilha_url"] = re.match(r"^https://docs\.google\.com/spreadsheets/d/[\w-]+", url).group(0) + "/edit"
    save(CONFIG, cfg)
    return {"ok": True}


def _painel_cfg():
    p = load(PAINEL_CFG, {})
    if not p.get("token"):
        p["token"] = secrets.token_urlsafe(18)
        save(PAINEL_CFG, p)
    return p


def iniciar_painel():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs
    p = _painel_cfg()
    token = p["token"]
    servidor = None
    for porta in [p.get("porta", 8765)] + list(range(8765, 8776)):
        try:
            servidor = ThreadingHTTPServer(("127.0.0.1", porta), None)
            break
        except OSError:
            continue
    if servidor is None:
        raise RuntimeError("nenhuma porta livre entre 8765 e 8775")
    porta = servidor.server_address[1]
    p["porta"] = porta
    save(PAINEL_CFG, p)
    hosts = {f"127.0.0.1:{porta}", f"localhost:{porta}"}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            corpo = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def _ok(self, exigir_header):
            if self.headers.get("Host") not in hosts:
                return False
            if exigir_header:
                return secrets.compare_digest(self.headers.get("X-Token", ""), token)
            q = parse_qs(urlparse(self.path).query)
            return secrets.compare_digest((q.get("t") or [""])[0], token)

        def do_GET(self):
            rota = urlparse(self.path).path
            if rota == "/":
                if not self._ok(False):
                    return self._json({"erro": "abra pelo app ou rode: tipbot.py painel"}, 403)
                corpo = PAINEL_HTML.replace("__TOKEN__", token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://fonts.gstatic.com; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)
                return
            if not self._ok(True):
                return self._json({"erro": "sem permissão"}, 403)
            try:
                if rota == "/api/setup/estado":
                    return self._json(setup_estado() if PAINEL.get("modo") == "setup" else {"modo": "painel"})
                if rota == "/api/estado":
                    return self._json(estado_painel())
                if rota == "/api/dialogos":
                    fut = asyncio.run_coroutine_threadsafe(listar_dialogos(), PAINEL["loop"])
                    return self._json({"ok": True, "dialogos": fut.result(timeout=90),
                                       "ligados": PAINEL["cfg"].get("canais", {})})
            except Exception as e:
                return self._json({"ok": False, "erro": str(e)[:300]}, 500)
            return self._json({"erro": "não existe"}, 404)

        def do_POST(self):
            if not self._ok(True):
                return self._json({"erro": "sem permissão"}, 403)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                dados = json.loads(self.rfile.read(min(n, 200_000)) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._json({"ok": False, "erro": "pedido inválido"}, 400)
            rota = urlparse(self.path).path
            try:
                if rota == "/api/canais":
                    return self._json(salvar_canais(dados.get("canais")))
                if PAINEL.get("modo") == "setup" and rota.startswith("/api/setup/"):
                    acao = {"planilha": lambda: setup_planilha(dados), "codigo": lambda: setup_codigo(dados),
                            "entrar": lambda: setup_entrar(dados), "sair": setup_sair_telegram,
                            "concluir": setup_concluir}.get(rota[len("/api/setup/"):])
                    if acao:
                        return self._json(acao())
                if rota == "/api/resultados":
                    return self._json(conferir_agora())
                if rota == "/api/reiniciar":
                    return self._json(reiniciar_leitor())
                if rota == "/api/atualizacao/procurar":
                    return self._json(procurar_atualizacao(PAINEL["cfg"]))
                if rota == "/api/atualizacao/instalar":
                    return self._json(instalar_atualizacao(PAINEL["cfg"]))
                if rota == "/api/planilha":
                    return self._json(guardar_link_planilha(dados.get("url")))
            except Exception as e:
                return self._json({"ok": False, "erro": str(e)[:300]}, 500)
            return self._json({"erro": "não existe"}, 404)

    servidor.RequestHandlerClass = H
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    (BASE / "painel.url").write_text(f"http://127.0.0.1:{porta}/?t={token}\n")
    os.chmod(BASE / "painel.url", 0o600)
    log(f"painel em http://127.0.0.1:{porta}/")
    return servidor


def abrir_painel(esperar=0):
    import time
    import webbrowser
    fim = time.time() + esperar
    while True:
        p = load(PAINEL_CFG, {})
        url_arq = BASE / "painel.url"
        if url_arq.exists() and p.get("token"):
            url = url_arq.read_text().strip()
            try:
                urllib.request.urlopen(url.split("?")[0] + "api/ping", timeout=2)
            except urllib.error.HTTPError:
                webbrowser.open(url)  # respondeu (403 sem código): o leitor está no ar
                return True
            except Exception:
                pass
        if time.time() >= fim:
            print("O leitor não está rodando agora. Ligue com: tipbot.py instalar")
            return False
        time.sleep(1)


# ---------------------------------------------------------------- primeira configuração pelo navegador
# Roda com "tipbot.py configurar_web": sobe a mesma página em modo de configuração (planilha, Telegram,
# canais) e, no fim, liga o leitor. O código e a senha do Telegram só passam por este computador:
# vão do navegador para este programa e daqui direto para o Telegram; não ficam gravados em lugar nenhum.
SETUP = {}
ERROS_TELEGRAM = {
    "PhoneNumberInvalidError": "Esse número não é válido no Telegram. Confira o DDD e o número.",
    "PhoneNumberBannedError": "Esse número está bloqueado no Telegram.",
    "PhoneCodeInvalidError": "Código errado. Confira o código que chegou no app do Telegram.",
    "PhoneCodeExpiredError": "Esse código venceu. Clique em Reenviar código.",
    "PasswordHashInvalidError": "Senha de duas etapas errada.",
    "FloodWaitError": "O Telegram pediu para esperar um pouco antes de tentar de novo.",
    "ApiIdInvalidError": "A chave do Telegram do kit não vale. Fale com quem te mandou o kit.",
}


def _erro_tg(e):
    nome = type(e).__name__
    msg = ERROS_TELEGRAM.get(nome)
    if nome == "FloodWaitError" and getattr(e, "seconds", None):
        msg = f"O Telegram pediu para esperar {int(e.seconds) // 60 + 1} min antes de tentar de novo."
    return msg or f"O Telegram recusou: {e}"


def _rodar(coro, timeout=90):
    return asyncio.run_coroutine_threadsafe(coro, PAINEL["loop"]).result(timeout=timeout)


async def _cliente_setup():
    from telethon import TelegramClient
    cfg = PAINEL["cfg"]
    if PAINEL.get("client") is None:
        if not (cfg.get("api_id") and cfg.get("api_hash")):
            raise RuntimeError("faltam as chaves do Telegram")
        c = TelegramClient(SESSION, int(cfg["api_id"]), cfg["api_hash"])
        await c.connect()
        PAINEL["client"] = c
    return PAINEL["client"]


async def _telegram_info():
    cfg = PAINEL["cfg"]
    if not (cfg.get("api_id") and cfg.get("api_hash")):
        return {"conectado": False, "sem_chaves": True}
    c = await _cliente_setup()
    if not await c.is_user_authorized():
        return {"conectado": False}
    me = await c.get_me()
    tel = (me.phone or "")
    return {"conectado": True, "nome": " ".join(x for x in (me.first_name, me.last_name) if x),
            "telefone": ("+" + tel[:4] + " •••• " + tel[-4:]) if len(tel) > 8 else ""}


def setup_estado():
    cfg = PAINEL["cfg"]
    kit = SETUP.get("kit", {})
    tem_google = bool(kit.get("google_client") and SETUP.get("receita"))
    if cfg.get("sheet_id"):
        planilha = {"ok": True, "tipo": "google", "link": link_planilha(cfg["sheet_id"])}
    elif cfg.get("url"):
        planilha = {"ok": True, "tipo": "apps_script", "link": cfg.get("planilha_url", "")}
    else:
        planilha = {"ok": False}
    try:
        tg = _rodar(_telegram_info(), timeout=30)
    except Exception as e:
        tg = {"conectado": False, "erro": str(e)[:200]}
    return {"modo": "setup", "versao": VERSAO, "planilha": planilha, "pode_criar": tem_google,
            "trabalho": SETUP.get("trabalho"), "telegram": tg, "precisa_senha": bool(SETUP.get("precisa_senha")),
            "codigo_enviado": bool(SETUP.get("hash")), "canais": cfg.get("canais", {}),
            "concluido": bool(SETUP.get("concluido"))}


def setup_planilha(dados):
    cfg = PAINEL["cfg"]
    acao = dados.get("acao")
    if acao == "manter":
        return {"ok": bool(cfg.get("sheet_id") or cfg.get("url"))}
    if acao == "url":  # sem Google no kit: planilha ligada pelo Apps Script
        u = str(dados.get("url") or "").strip()
        if not url_ok(u):
            return {"ok": False, "erro": "Esse não é o link do App da Web (começa com https://script.google.com e termina em /exec)."}
        cfg["url"] = u
        cfg.pop("sheet_id", None)
        save(CONFIG, cfg)
        try:
            r = testar(silencioso=True)
        except Exception as e:
            r = {"ok": False, "erro": str(e)}
        if r.get("ok"):
            return {"ok": True}
        if "token" in str(r.get("erro", "")):
            return {"ok": False, "erro": "Essa planilha já está ligada a outro leitor. No Apps Script: engrenagem > Propriedades do script > apague TOKEN e tente de novo."}
        return {"ok": False, "erro": "A planilha não respondeu. Confira se a implantação está 'Executar como: Eu' e 'Quem pode acessar: Qualquer pessoa'."}
    if acao == "criar":
        if (SETUP.get("trabalho") or {}).get("estado") == "andando":
            return {"ok": True}
        kit, receita = SETUP.get("kit", {}), SETUP.get("receita")
        if not (kit.get("google_client") and receita):
            return {"ok": False, "erro": "Este kit não cria planilha sozinho."}

        def trabalho():
            SETUP["trabalho"] = {"estado": "andando", "texto": "Esperando você entrar no Google na outra aba…"}
            try:
                if not GOOGLE.exists():
                    google_login(kit["google_client"])
                SETUP["trabalho"] = {"estado": "andando", "texto": "Montando a sua planilha…", "passo": 0, "total": len(receita["steps"])}

                def andou(i, total):
                    SETUP["trabalho"] = {"estado": "andando", "texto": "Montando a sua planilha…", "passo": i, "total": total}
                sid = criar_planilha(receita, progresso=andou)
                cfg["sheet_id"] = sid
                cfg.pop("url", None)
                save(CONFIG, cfg)
                SETUP["trabalho"] = {"estado": "pronto", "texto": "Planilha criada no seu Google Drive."}
            except Exception as e:
                SETUP["trabalho"] = {"estado": "erro", "texto": f"Não consegui criar a planilha: {str(e)[:200]}"}
        threading.Thread(target=trabalho, daemon=True).start()
        return {"ok": True}
    return {"ok": False, "erro": "ação desconhecida"}


def _telefone(t):
    d = re.sub(r"\D", "", str(t or ""))
    if not d:
        return ""
    if str(t).strip().startswith("+"):
        return "+" + d
    if len(d) in (10, 11):  # DDD + número brasileiro
        return "+55" + d
    return "+" + d


def setup_codigo(dados):
    tel = _telefone(dados.get("telefone"))
    if len(tel) < 10:
        return {"ok": False, "erro": "Digite o número com DDD."}

    async def pedir():
        c = await _cliente_setup()
        r = await c.send_code_request(tel)
        return r.phone_code_hash
    try:
        SETUP["hash"] = _rodar(pedir())
        SETUP["telefone"] = tel
        SETUP["precisa_senha"] = False
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "erro": _erro_tg(e)}


def setup_entrar(dados):
    codigo = re.sub(r"\D", "", str(dados.get("codigo") or ""))
    senha = dados.get("senha")

    async def entrar():
        from telethon.errors import SessionPasswordNeededError
        c = await _cliente_setup()
        if senha:
            await c.sign_in(password=str(senha))
            return "ok"
        try:
            await c.sign_in(SETUP.get("telefone"), codigo, phone_code_hash=SETUP.get("hash"))
        except SessionPasswordNeededError:
            return "senha"
        return "ok"
    if not senha and len(codigo) < 5:
        return {"ok": False, "erro": "Digite o código que chegou no Telegram."}
    try:
        r = _rodar(entrar())
    except Exception as e:
        return {"ok": False, "erro": _erro_tg(e)}
    if r == "senha":
        SETUP["precisa_senha"] = True
        return {"ok": True, "precisa_senha": True}
    SETUP["precisa_senha"] = False
    return {"ok": True}


def setup_sair_telegram():
    async def sair():
        c = await _cliente_setup()
        await c.log_out()
        PAINEL["client"] = None
    try:
        _rodar(sair())
    except Exception:
        pass
    SETUP.pop("hash", None)
    return {"ok": True}


def setup_concluir():
    cfg = PAINEL["cfg"]
    if not (cfg.get("sheet_id") or cfg.get("url")):
        return {"ok": False, "erro": "Falta a planilha (passo 1)."}
    if not cfg.get("canais"):
        return {"ok": False, "erro": "Escolha pelo menos um canal (passo 3)."}
    try:
        if not _rodar(_telegram_info(), timeout=30).get("conectado"):
            return {"ok": False, "erro": "Falta entrar no Telegram (passo 2)."}
    except Exception as e:
        return {"ok": False, "erro": f"Telegram: {e}"}
    save(CONFIG, cfg)
    SETUP["concluido"] = True
    SETUP["fim"].set()
    return {"ok": True}


def configurar_web():
    """Primeira configuração pelo navegador. Termina ligando o leitor."""
    import time
    import webbrowser
    plist = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    if plist.exists():  # o leitor rodando prende a sessão do Telegram
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        time.sleep(2)
    cfg = load(CONFIG, {})
    kit = kit_padrao()
    for c in ("api_id", "api_hash", "claude_key"):
        if kit.get(c) and not cfg.get(c):
            cfg[c] = kit[c]
    cfg.setdefault("token", secrets.token_urlsafe(24))
    cfg.setdefault("canais", {})
    save(CONFIG, cfg)
    SETUP.update(kit=kit, receita=load(Path(__file__).resolve().parent / "modelo.json", None) or load(BASE / "modelo.json", None),
                 fim=threading.Event())
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    PAINEL.update(loop=loop, client=None, cfg=cfg, estado={}, modo="setup")
    servidor = iniciar_painel()
    url = (BASE / "painel.url").read_text().strip()
    print("\nA configuração abriu no navegador. Deixe esta janela aberta até terminar.")
    print("Se o navegador não abriu, copie este endereço:", url)
    webbrowser.open(url)
    SETUP["fim"].wait()
    time.sleep(1.5)  # deixa a página receber a resposta
    if PAINEL.get("client"):
        try:
            _rodar(PAINEL["client"].disconnect(), timeout=20)
        except Exception:
            pass
    servidor.shutdown()
    servidor.server_close()
    print("Configuração pronta. Ligando o leitor...")
    instalar(abrir=False)
    print("Pronto! O painel abre sozinho no navegador. Pode fechar esta janela.")


PAINEL_HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Leitor de Tips</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#F3F4FA;--card:#FFFFFF;--ink:#16163A;--muted:#5B5E7A;--line:#ECEDF5;--border:#D5D7E8;--accent:#5B3DF5;--accent-ink:#3A20C4;--accent-soft:#E9E5FF;--ok:#13A26E;--ok-ink:#0B6B4B;--ok-soft:#DDF5EA;--warn:#E0A100;--warn-ink:#7A5300;--warn-soft:#FFF4D6;--bad:#C0392B;--bad-ink:#A12A1E;--bad-soft:#FDE3E0;--dark:#16163A}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,system-ui,-apple-system,sans-serif;font-size:15px}
a{color:#4B2FE0}a:hover{color:#3A20C4}
h1,h2,.num{font-family:"Space Grotesk",Inter,sans-serif}
.wrap{max-width:1216px;margin:0 auto;padding:28px 32px 48px;display:flex;flex-direction:column;gap:24px}
header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:16px}
.marca{display:flex;align-items:center;gap:14px}
.logo{width:48px;height:48px;border-radius:14px;background:var(--accent);display:flex;align-items:center;justify-content:center}
h1{margin:0;font-size:26px;font-weight:700;letter-spacing:-.5px}
.sub{font-size:13px;color:var(--muted)}
.acoes{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:10px 16px;border-radius:999px;font-weight:600;font-size:14px}
.pill.ok{background:var(--ok-soft);color:var(--ok-ink)}.pill.bad{background:var(--bad-soft);color:var(--bad-ink)}
.dot{width:10px;height:10px;border-radius:50%;flex:none;display:inline-block}
.btn{height:44px;padding:0 18px;border-radius:12px;border:1.5px solid var(--border);background:#fff;color:var(--ink);font:600 14px Inter,sans-serif;cursor:pointer;display:inline-flex;align-items:center;gap:8px;text-decoration:none}
.btn:hover{border-color:#B9BCD3;color:var(--ink)}
.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}.btn.pri:hover{background:#4B2FE0;color:#fff}
.btn.verde{background:#0F8A5F;border-color:#0F8A5F;color:#fff;justify-content:center}.btn.verde:hover{background:#0C7550;color:#fff}
.btn:disabled{opacity:.55;cursor:default}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}
.card{background:var(--card);border-radius:18px;padding:20px;display:flex;flex-direction:column;gap:10px;min-width:0}
.lab{font-size:13px;font-weight:600;color:var(--muted)}
.num{font-size:40px;font-weight:700;line-height:1.1}
.con{display:flex;align-items:center;gap:8px;font-size:15px;font-weight:600}
.cols{display:flex;flex-wrap:wrap;gap:20px;align-items:flex-start}
.main{flex:999 1 560px;min-width:0}
.side{flex:1 1 340px;min-width:0;display:flex;flex-direction:column;gap:20px}
.box{background:var(--card);border-radius:20px;padding:24px;display:flex;flex-direction:column;gap:14px}
h2{margin:0;font-size:20px;font-weight:700}
.topo{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
.filtros{display:flex;gap:8px}
.chip{height:36px;padding:0 14px;border-radius:999px;border:1.5px solid var(--border);background:#fff;color:var(--ink);font:600 13px Inter,sans-serif;cursor:pointer}
.chip.on{background:var(--dark);border-color:var(--dark);color:#fff}
.tabela{overflow-x:auto}
.grade{display:grid;grid-template-columns:50px 100px minmax(0,2fr) minmax(0,1.3fr) 50px 180px;gap:12px;align-items:center;padding:14px 12px;min-width:0}
.grade.cab{padding:0 12px 10px;font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.grade.lin{border-top:1px solid var(--line);font-size:14px}
.hora{font-weight:600;color:var(--muted)}
.tip{display:inline-flex;align-items:center;gap:8px;font-weight:600;min-width:0}
.sq{width:12px;height:12px;border-radius:4px;flex:none}
.corte{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.aposta{font-family:"Space Grotesk",sans-serif;font-weight:600}
.sit{justify-self:start;padding:6px 12px;border-radius:999px;font-size:13px;font-weight:600}
.s-ok{background:var(--ok-soft);color:var(--ok-ink)}.s-bad{background:var(--bad-soft);color:var(--bad-ink)}.s-warn{background:#FFF0D1;color:var(--warn-ink)}.s-neu{background:var(--line);color:#3C3F5C}
.vazio{padding:28px 12px;color:var(--muted);text-align:center;border-top:1px solid var(--line)}
.canal{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:12px}
.letra{width:36px;height:36px;border-radius:10px;color:#fff;display:flex;align-items:center;justify-content:center;font:700 15px "Space Grotesk",sans-serif;flex:none}
.cn{display:flex;flex-direction:column;gap:2px;min-width:0}
.cn b{font-size:15px}.cn span{font-size:12px;color:var(--muted)}
.faixa{display:flex;align-items:center;gap:10px;padding:12px 14px;border-radius:12px;font-size:13px;font-weight:600}
.faixa.warn{background:var(--warn-soft);color:var(--warn-ink)}.faixa.ok{background:var(--ok-soft);color:var(--ok-ink)}.faixa.bad{background:var(--bad-soft);color:var(--bad-ink)}
.txt{margin:0;font-size:14px;line-height:1.5;color:#3C3F5C}
.escuro{background:var(--dark);color:#fff}
.av{display:flex;gap:10px;font-size:14px;line-height:1.45}
.av .dot{width:8px;height:8px;margin-top:7px}
.av small{color:#A9ABC7;display:block;font-size:12px}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--dark);color:#fff;padding:14px 20px;border-radius:14px;font-weight:600;box-shadow:0 10px 30px rgba(22,22,58,.25);display:none;max-width:90vw}
/* canais */
.cab2{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:16px}
.cab2 h1{font-size:30px}
.busca{display:flex;align-items:center;gap:12px;height:56px;padding:0 18px;border-radius:16px;background:#fff;border:2px solid var(--accent)}
.busca input{flex:1;border:none;outline:none;font:500 16px Inter,sans-serif;color:var(--ink);background:transparent;min-width:0}
.lista{background:#fff;border-radius:20px;padding:8px 0;overflow-x:auto}
.g2{display:grid;grid-template-columns:56px minmax(0,1fr) 280px 100px;gap:14px;align-items:center;padding:12px 22px;min-width:640px}
.g2.cab{font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.g2.lin{border-top:1px solid var(--line)}
.g2.lin.marcado{background:#FAF9FF}
.check{width:44px;height:44px;display:flex;align-items:center;justify-content:center;cursor:pointer}
.check input{width:24px;height:24px;accent-color:var(--accent);cursor:pointer}
.av2{width:38px;height:38px;flex:none;border-radius:50%;color:#fff;display:flex;align-items:center;justify-content:center;font:700 15px "Space Grotesk",sans-serif}
.nome{height:44px;padding:0 14px;border-radius:12px;border:1.5px solid var(--border);font:600 15px Inter,sans-serif;color:var(--ink);background:#fff;width:100%}
.nome:disabled{background:#F6F6FA;color:#8A8DA8}
.tag{justify-self:start;padding:5px 10px;border-radius:8px;font-size:12px;font-weight:600}
.rodape{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:16px;padding:18px 22px;border-radius:18px;background:var(--dark);color:#fff;position:sticky;bottom:16px}
.rodape .btn{border-color:#4A4C70;background:transparent;color:#fff}
.rodape .btn.pri{background:var(--accent);border-color:var(--accent)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
@media (max-width:1100px){.grade{min-width:720px}}
@media (max-width:900px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.wrap{padding:20px 16px 40px}}
</style>
</head>
<body>
<div id="app"></div>
<div class="toast" id="toast" role="status"></div>
<script>
const TOKEN = "__TOKEN__";
const ICONE = '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#FFFFFF" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 3 2 11l7 3 3 7 4-6"></path><path d="m9 14 7-6"></path></svg>';
let E = null, filtro = "todas", dialogos = null, escolha = {}, termo = "";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function api(rota, corpo) {
  const r = await fetch(rota, {method: corpo ? "POST" : "GET", headers: {"X-Token": TOKEN, "Content-Type": "application/json"}, body: corpo ? JSON.stringify(corpo) : undefined});
  return r.json();
}
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.style.display = "block"; clearTimeout(toast.t); toast.t = setTimeout(() => t.style.display = "none", 4000); }
function sitClasse(s) { s = s || ""; if (/^Green|^Meio green|^Lançada/.test(s)) return "s-ok"; if (/^Red|^Meio red/.test(s)) return "s-bad"; if (/^Push/.test(s)) return "s-neu"; return "s-warn"; }
function inicial(n) { const m = String(n || "").match(/[\p{L}\p{N}]/u); return m ? m[0].toUpperCase() : "?"; }
function tom(hex) { return hex + "1A"; }
function hhmm(iso) { return iso ? String(iso).slice(11, 16) : ""; }

function telaPainel() {
  const s = E.stats, c = E.conexoes, pl = c.planilha, pc = c.placares;
  const ult = s.ultima;
  const tips = E.tips.filter((t) => filtro === "todas" || (t.tipo === "tip" && t.situacao !== "Lançada"));
  const planilhaOk = !pl || pl.ok;
  const esperando = pc && pc.esperando ? pc.esperando : 0;
  return `
  <div class="wrap">
  <header>
    <div class="marca"><div class="logo">${ICONE}</div><div><h1>Leitor de Tips</h1><div class="sub">${esc(E.hoje)} · versão ${esc(E.versao)}</div></div></div>
    <div class="acoes">
      ${c.telegram ? `<span class="pill ok"><span class="dot" style="background:var(--ok)"></span>Rodando · lendo ${E.canais_ligados} canais</span>`
                   : `<span class="pill bad"><span class="dot" style="background:var(--bad)"></span>Sem conexão com o Telegram</span>`}
      ${E.atualizacao_ok ? `<button class="btn" id="procurar-atualizacao" type="button">Procurar atualização</button>` : ""}
      <button class="btn" id="reiniciar" type="button">Reiniciar</button>
      ${E.planilha_url ? `<a class="btn pri" href="${esc(E.planilha_url)}" target="_blank" rel="noopener">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFFFFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"></rect><path d="M3 9h18M9 21V9"></path></svg>Abrir planilha</a>`
        : `<button class="btn pri" id="definir" type="button">Definir link da planilha</button>`}
    </div>
  </header>
  ${E.atualizacao ? `<div class="faixa warn" style="display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:16px"><span><b>Nova versão ${esc(E.atualizacao.versao)} disponível.</b> ${esc(E.atualizacao.notas || "")}</span><button class="btn pri" id="atualizar-agora" type="button">Atualizar agora</button></div>` : ""}
  ${E.atualizacao_erro ? `<div class="faixa bad" style="margin-bottom:16px">${esc(E.atualizacao_erro)}</div>` : ""}
  <section class="stats">
    <div class="card"><span class="lab">Tips lidas hoje</span><span class="num" style="color:#4B2FE0">${s.tips_hoje}</span><span class="sub">${s.lancadas} lançadas · ${s.conferir} para conferir</span></div>
    <div class="card"><span class="lab">Última tip</span><span class="num" style="color:#1F6FA8">${ult ? esc(ult.hora) : "—"}</span><span class="sub corte">${ult ? esc(ult.tipster + " · " + ult.jogo) : "Nenhuma tip hoje ainda"}</span></div>
    <div class="card"><span class="lab">Resultados automáticos</span><span class="num" style="color:#0F8A5F">${s.resultados_hoje}</span><span class="sub">${c.resultados_ligado ? "marcados hoje" + (s.proxima ? " · próxima conferência " + esc(s.proxima) : "") : "desligado"}</span></div>
    <div class="card"><span class="lab">Conexões</span>
      <span class="con"><span class="dot" style="background:${c.telegram ? "var(--ok)" : "var(--bad)"}"></span>Telegram</span>
      <span class="con" title="${esc(pl && pl.erro || "")}"><span class="dot" style="background:${planilhaOk ? "var(--ok)" : "var(--bad)"}"></span>Planilha Google${planilhaOk ? "" : " com erro"}</span>
      <span class="con" title="${esc(pc && pc.erro || "")}"><span class="dot" style="background:${!pc ? "#B9BCD3" : !pc.ok ? "var(--bad)" : esperando ? "var(--warn)" : "var(--ok)"}"></span>Placares (ESPN)${!pc ? "" : !pc.ok ? " fora do ar" : esperando ? " atrasados" : ""}</span>
    </div>
  </section>
  <div class="cols">
    <section class="box main">
      <div class="topo"><h2>Últimas tips</h2>
        <div class="filtros"><button class="chip ${filtro === "todas" ? "on" : ""}" data-f="todas" type="button">Todas</button><button class="chip ${filtro === "conferir" ? "on" : ""}" data-f="conferir" type="button">Para conferir</button></div>
      </div>
      <div class="tabela">
        <div class="grade cab"><span>Hora</span><span>Tipster</span><span>Jogo</span><span>Aposta</span><span>Odd</span><span>Situação</span></div>
        ${tips.length ? tips.map((t) => `
        <div class="grade lin">
          <span class="hora">${esc(t.hora || hhmm(t.quando))}</span>
          <span class="tip"><span class="sq" style="background:${esc(t.cor)}"></span><span class="corte">${esc(t.tipster)}</span></span>
          <span class="corte" title="${esc(t.jogo)}">${esc(t.jogo)}</span>
          <span class="aposta corte" title="${esc(t.aposta)}">${esc(t.aposta)}</span>
          <span style="font-weight:600">${esc(t.odd ? String(t.odd).replace(".", ",") : (t.placar || "—"))}</span>
          <span class="sit ${sitClasse(t.situacao)}">${esc(t.situacao)}</span>
        </div>`).join("") : `<div class="vazio">${filtro === "todas" ? "As tips vão aparecer aqui assim que chegarem." : "Nada para conferir."}</div>`}
      </div>
    </section>
    <aside class="side">
      <section class="box">
        <div class="topo"><h2>Canais</h2><a href="#canais" style="font-size:14px;font-weight:600">Editar canais</a></div>
        ${E.canais.map((k) => `
        <div class="canal" style="background:${tom(k.cor)}">
          <span class="letra" style="background:${esc(k.cor)}">${esc(inicial(k.nome))}</span>
          <div class="cn"><b class="corte">${esc(k.nome)}</b><span>${k.tips_hoje ? k.tips_hoje + (k.tips_hoje > 1 ? " tips hoje" : " tip hoje") : "nenhuma tip hoje"}</span></div>
        </div>`).join("") || `<p class="txt">Nenhum canal ligado. <a href="#canais">Escolher canais</a></p>`}
      </section>
      <section class="box">
        <h2>Resultado automático</h2>
        <p class="txt">Confere o placar a cada 30 min e marca green, red ou meio nas apostas de gols, 1X2 e handicap asiático.</p>
        ${!pc ? "" : !pc.ok ? `<div class="faixa bad">Não consegui falar com a ESPN na última conferência.</div>`
          : esperando ? `<div class="faixa warn">${esperando} jogo(s) já terminados esperando o placar final da ESPN</div>`
          : `<div class="faixa ok">Tudo em dia na última conferência (${esc(hhmm(pc.quando))})</div>`}
        <button class="btn verde" id="conferir" type="button" ${E.conferindo ? "disabled" : ""}>${E.conferindo ? "Conferindo…" : "Conferir agora"}</button>
      </section>
      <section class="box escuro">
        <h2 style="font-size:18px">Avisos</h2>
        ${E.avisos.length ? E.avisos.map((a) => `
        <div class="av"><span class="dot" style="background:${a.nivel === "erro" ? "#FF8A7A" : a.nivel === "ok" ? "#7CE0B5" : "#FFB020"}"></span>
        <span>${esc(a.texto)}<small>${esc(hhmm(a.quando))}</small></span></div>`).join("") : `<p class="txt" style="color:#C9CBE0">Nenhum aviso.</p>`}
      </section>
    </aside>
  </div>
  </div>`;
}

function telaCanais(setup) {
  const volta = setup ? "" : `<a href="#" style="font-size:14px;font-weight:600;text-decoration:none">← Voltar ao painel</a>`;
  if (!dialogos) return `<div class="wrap">${volta}<div class="box"><h2>Buscando seus canais no Telegram…</h2><p class="txt">Isso leva alguns segundos.</p></div></div>`;
  const t = termo.trim().toLowerCase();
  const lista = dialogos.filter((d) => !t || d.nome.toLowerCase().includes(t) || escolha[d.id]);
  const marcados = Object.keys(escolha).length;
  const nomes = [...new Set(Object.values(escolha).map((n) => n.trim()).filter(Boolean))];
  return `
  <div class="wrap" style="max-width:1000px">
  <div class="cab2">
    <div style="display:flex;flex-direction:column;gap:6px">
      ${setup ? `<span style="align-self:flex-start;padding:6px 12px;border-radius:999px;background:#E3F1FB;color:#1B5E8C;font-size:13px;font-weight:700">Passo 3 de 4</span>` : volta}
      <h1>Quais canais são de tipster?</h1>
      <p class="txt" style="font-size:15px;color:var(--muted)">Marque os canais e confira o nome que vai aparecer na planilha. Os canais de transmissão vêm primeiro.</p>
    </div>
    <span class="pill" style="background:var(--accent-soft);color:var(--accent-ink)">${marcados} marcado${marcados === 1 ? "" : "s"}</span>
  </div>
  <label class="busca">
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#5B5E7A" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.5-3.5"></path></svg>
    <span class="sr">Procurar canal</span>
    <input type="search" id="busca" placeholder="Procurar pelo nome (ex.: tips)" value="${esc(termo)}">
    <span class="sub">${dialogos.length} chats</span>
  </label>
  <section class="lista">
    <div class="g2 cab"><span>Ler?</span><span>Canal no Telegram</span><span>Nome na planilha</span><span>Tipo</span></div>
    ${lista.map((d) => {
      const on = d.id in escolha;
      const cor = on ? "var(--accent)" : "#7F8C8D";
      return `
    <div class="g2 lin ${on ? "marcado" : ""}">
      <label class="check"><input type="checkbox" data-id="${esc(d.id)}" ${on ? "checked" : ""} aria-label="Ler ${esc(d.nome)}"></label>
      <div style="display:flex;align-items:center;gap:12px;min-width:0">
        <span class="av2" style="background:${cor}">${esc(inicial(d.nome))}</span>
        <div class="cn"><b class="corte">${esc(d.nome)}</b><span>${d.ultima ? "Última mensagem " + esc(d.ultima.slice(8, 10) + "/" + d.ultima.slice(5, 7) + " " + d.ultima.slice(11, 16)) : ""}</span></div>
      </div>
      <input class="nome" data-nome="${esc(d.id)}" value="${esc(on ? escolha[d.id] : "")}" placeholder="${esc(sugestao(d.nome))}" aria-label="Nome na planilha para ${esc(d.nome)}" ${on ? "" : "disabled"}>
      <span class="tag" style="background:${d.transmissao ? "var(--accent-soft)" : "var(--line)"};color:${d.transmissao ? "var(--accent-ink)" : "#3C3F5C"}">${d.transmissao ? "Canal" : "Grupo"}</span>
    </div>`; }).join("") || `<div class="vazio">Nenhum canal com “${esc(termo)}” no nome.</div>`}
  </section>
  <div class="rodape">
    <span>Vão para a planilha: <strong>${nomes.length ? esc(nomes.join(", ")) : "nenhum ainda"}</strong></span>
    <div style="display:flex;gap:10px">${setup ? `<button class="btn" type="button" data-ir="2">← Voltar</button>` : `<a class="btn" href="#">Cancelar</a>`}<button class="btn pri" id="salvar" type="button">${setup ? "Salvar e continuar →" : "Salvar canais"}</button></div>
  </div>
  </div>`;
}

function sugestao(nome) { return nome.replace(/[^\p{L}\p{N}\s&.\-+']/gu, " ").replace(/\s+/g, " ").trim().slice(0, 30) || nome; }

function desenhar() {
  const app = $("#app");
  if (MODO === "setup" ? !S : !E) { app.innerHTML = `<div class="wrap"><div class="box"><h2>Conectando ao leitor…</h2></div></div>`; return; }
  const foco = document.activeElement && document.activeElement.id === "busca";
  app.innerHTML = MODO === "setup" ? telaSetup() : location.hash === "#canais" ? telaCanais(false) : telaPainel();
  if (foco) { const b = $("#busca"); b.focus(); b.setSelectionRange(b.value.length, b.value.length); }
}

document.addEventListener("click", async (ev) => {
  const el = ev.target.closest("button,[data-f]");
  if (!el) return;
  if (MODO === "setup" && (el.id.startsWith("s-") || el.dataset.ir)) return acaoSetup(el);
  if (el.dataset.f) { filtro = el.dataset.f; desenhar(); return; }
  if (el.id === "conferir") { el.disabled = true; el.textContent = "Conferindo…"; await api("/api/resultados", {}); toast("Conferindo os placares. O resultado aparece nos avisos."); setTimeout(atualizar, 1500); }
  if (el.id === "reiniciar") { if (!confirmar("Reiniciar o leitor? Ele volta sozinho em uns 30 segundos.")) return; await api("/api/reiniciar", {}); toast("Reiniciando… a página volta sozinha."); E = null; desenhar(); }
  if (el.id === "atualizar-agora") {
    if (!confirmar("Atualizar o leitor para a versão " + E.atualizacao.versao + "? Ele reinicia sozinho em uns 30 segundos.")) return;
    el.disabled = true; el.textContent = "Atualizando…";
    const r = await api("/api/atualizacao/instalar", {});
    if (!r.ok) { toast(r.erro || "Não consegui atualizar."); el.disabled = false; el.textContent = "Atualizar agora"; return; }
    toast("Atualizado. Reiniciando… a página volta sozinha."); E = null; desenhar();
  }
  if (el.id === "procurar-atualizacao") {
    el.disabled = true; el.textContent = "Procurando…";
    const r = await api("/api/atualizacao/procurar", {});
    toast(r.ok ? (r.nova ? "Tem versão nova! Veja o aviso no topo." : "Você já está na versão mais recente.") : r.erro); atualizar();
  }
  if (el.id === "definir") {
    const url = window.prompt("Cole o link da sua planilha do Google:");
    if (!url) return;
    const r = await api("/api/planilha", {url}); toast(r.ok ? "Link salvo." : r.erro); atualizar();
  }
  if (el.id === "salvar") {
    const canais = {};
    for (const [id, n] of Object.entries(escolha)) { const d = dialogos.find((x) => x.id === id); canais[id] = (n || "").trim() || sugestao(d ? d.nome : id); }
    el.disabled = true; el.textContent = "Salvando…";
    const r = await api("/api/canais", {canais});
    if (r.ok && MODO === "setup") { toast("Canais salvos: " + r.nomes.join(", ")); await carregarSetup(); return irPara(4); }
    if (r.ok) { toast("Canais salvos: " + r.nomes.join(", ")); location.hash = ""; atualizar(); } else { toast(r.erro || "Não consegui salvar."); el.disabled = false; el.textContent = "Salvar canais"; }
  }
});
function confirmar(msg) { return window.confirm(msg); }
document.addEventListener("change", (ev) => {
  const id = ev.target.dataset && ev.target.dataset.id;
  if (!id) return;
  if (ev.target.checked) { const d = dialogos.find((x) => x.id === id); escolha[id] = escolha[id] || sugestao(d.nome); } else { delete escolha[id]; }
  desenhar();
});
document.addEventListener("input", (ev) => {
  if (ev.target.id === "busca") { termo = ev.target.value; desenhar(); return; }
  const id = ev.target.dataset && ev.target.dataset.nome;
  if (id && id in escolha) { escolha[id] = ev.target.value; const r = document.querySelector(".rodape strong"); if (r) { const nomes = [...new Set(Object.values(escolha).map((n) => n.trim()).filter(Boolean))]; r.textContent = nomes.join(", ") || "nenhum ainda"; } }
});
document.addEventListener("keydown", (ev) => {
  if (MODO !== "setup" || ev.key !== "Enter" || !ev.target.id) return;
  const alvo = {"s-tel": "s-enviar", "s-codigo": "s-entrar", "s-senha": "s-senha-ok", "s-url": "s-testar"}[ev.target.id];
  if (alvo && $("#" + alvo)) $("#" + alvo).click();
});
window.addEventListener("hashchange", async () => {
  if (MODO === "setup") return;
  if (location.hash === "#canais") {
    dialogos = null; desenhar();
    const r = await api("/api/dialogos");
    if (!r.ok) { toast(r.erro || "Não consegui buscar os canais."); location.hash = ""; return; }
    dialogos = r.dialogos; escolha = {...r.ligados}; termo = "";
  }
  desenhar();
});
async function atualizar() {
  if (MODO === "setup") return;
  try { E = await api("/api/estado"); } catch (e) { E = null; }
  if (location.hash !== "#canais") desenhar();
}
// ---------- primeira configuração ----------
let MODO = "painel", S = null, passo = 0, ocupado = false, form = {telefone: "", codigo: "", senha: "", url: ""}, ligando = false;
const PASSOS = ["Planilha", "Telegram", "Canais", "Pronto"];
function passoInicial() {
  if (!S.planilha.ok) return 1;
  if (!S.telegram.conectado) return 2;
  if (!Object.keys(S.canais || {}).length) return 3;
  return 4;
}
function barraPassos() {
  return `<ol style="list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px">
  ${PASSOS.map((nome, i) => {
    const n = i + 1, feito = n < passo || (n === 1 && S.planilha.ok && passo > 1), atual = n === passo;
    const cor = atual ? "var(--accent)" : feito ? "var(--ok)" : "#DCDDEB";
    const txt = atual ? "var(--accent-ink)" : feito ? "var(--ok-ink)" : "var(--muted)";
    return `<li style="display:flex;flex-direction:column;gap:8px"><span style="height:8px;border-radius:99px;background:${cor}"></span>
      <span style="font-size:13px;font-weight:${atual ? 700 : 600};color:${txt}">${n} · ${nome}${feito ? " ✓" : ""}</span></li>`;
  }).join("")}</ol>`;
}
function caixaPasso(titulo, texto, corpo) {
  return `<section class="box" style="padding:36px;gap:22px;border-radius:24px">
    <div style="display:flex;flex-direction:column;gap:8px">
      <span style="align-self:flex-start;padding:6px 12px;border-radius:999px;background:#E3F1FB;color:#1B5E8C;font-size:13px;font-weight:700">Passo ${passo} de 4</span>
      <h1 style="font-size:32px">${titulo}</h1>
      <p class="txt" style="font-size:16px">${texto}</p>
    </div>${corpo}</section>`;
}
const campo = (id, rotulo, attrs) => `<div style="display:flex;flex-direction:column;gap:8px"><label for="${id}" style="font-size:14px;font-weight:600">${rotulo}</label><input id="${id}" class="nome" style="height:52px;font-size:18px" ${attrs}></div>`;
const seguro = `<div class="faixa ok" style="font-weight:500;line-height:1.5">
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#0B6B4B" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="flex:none"><rect x="4" y="10" width="16" height="11" rx="2"></rect><path d="M8 10V7a4 4 0 0 1 8 0v3"></path></svg>
  <span>O código e a senha vão só deste computador para o Telegram. Não ficam gravados e ninguém mais vê, nem quem fez o app.</span></div>`;

function telaSetup() {
  if (ligando) return `<div class="wrap" style="max-width:760px"><section class="box" style="padding:36px;align-items:center;text-align:center;gap:16px">
    <h1>Ligando o leitor…</h1><p class="txt">Em alguns segundos esta página vira o seu painel. Não feche o navegador.</p></section></div>`;
  if (passo === 3) return telaCanais(true);
  let corpo = "";
  const t = S.trabalho;
  if (passo === 1) {
    if (S.planilha.ok && !(t && t.estado === "andando")) {
      corpo = `<div class="faixa ok">Planilha ligada${S.planilha.link ? ` · <a href="${esc(S.planilha.link)}" target="_blank" rel="noopener">abrir</a>` : ""}</div>
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:10px">
        ${S.pode_criar ? `<button class="btn" type="button" id="s-criar">Criar outra planilha</button>` : "<span></span>"}
        <button class="btn pri" type="button" data-ir="2" style="height:52px;padding:0 28px">Continuar →</button></div>`;
    } else if (t && t.estado === "andando") {
      const pct = t.total ? Math.round(100 * (t.passo || 0) / t.total) : 8;
      corpo = `<div style="display:flex;flex-direction:column;gap:10px"><b>${esc(t.texto)}</b>
        <div style="height:12px;border-radius:99px;background:var(--line);overflow:hidden"><div style="height:100%;width:${pct}%;background:var(--accent);border-radius:99px;transition:width .4s"></div></div>
        <span class="sub">${t.total ? `${t.passo || 0} de ${t.total}` : "Se a aba do Google não abriu, confira se o navegador bloqueou."}</span></div>`;
    } else if (S.pode_criar) {
      corpo = `${t && t.estado === "erro" ? `<div class="faixa bad">${esc(t.texto)}</div>` : ""}
      <div class="faixa ok" style="font-weight:500;line-height:1.5"><span>Vai abrir uma aba do Google: entre na sua conta e clique em Continuar. O app só mexe na planilha que ele mesmo criar; o resto do seu Drive fica fechado para ele.</span></div>
      <button class="btn pri" type="button" id="s-criar" style="height:52px;justify-content:center;font-size:16px">Criar minha planilha no Google</button>`;
    } else {
      corpo = `${campo("s-url", "Link do App da Web da planilha (termina em /exec)", `value="${esc(form.url)}" placeholder="https://script.google.com/…/exec"`)}
      <button class="btn pri" type="button" id="s-testar" style="height:52px;justify-content:center">Testar e continuar</button>`;
    }
    return moldura(caixaPasso("Sua planilha", "É nela que as tips vão entrar sozinhas, com o painel, as métricas e os gráficos.", corpo));
  }
  if (passo === 2) {
    const tg = S.telegram;
    if (tg.conectado) {
      corpo = `<div class="faixa ok">Conectado como ${esc(tg.nome || "você")}${tg.telefone ? " · " + esc(tg.telefone) : ""}</div>
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:10px">
        <button class="btn" type="button" id="s-sair">Usar outra conta</button>
        <button class="btn pri" type="button" data-ir="3" style="height:52px;padding:0 28px">Continuar →</button></div>`;
    } else if (tg.sem_chaves) {
      corpo = `<div class="faixa bad">Este kit veio sem a chave do Telegram. Fale com quem te mandou o kit.</div>`;
    } else if (S.precisa_senha) {
      corpo = `${campo("s-senha", "Sua senha de duas etapas do Telegram", `type="password" autocomplete="current-password" value=""`)}
      ${seguro}<button class="btn pri" type="button" id="s-senha-ok" style="height:52px;justify-content:center">Entrar</button>`;
    } else if (S.codigo_enviado) {
      corpo = `${campo("s-codigo", "Código que chegou no app do Telegram", `inputmode="numeric" autocomplete="one-time-code" placeholder="5 números" value="${esc(form.codigo)}" style="height:52px;font:600 22px 'Space Grotesk',sans-serif;letter-spacing:8px"`)}
      <span class="sub">Tem senha de duas etapas no Telegram? Ela é pedida logo depois.</span>
      ${seguro}
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:10px">
        <button class="btn" type="button" id="s-reenviar">Trocar número / reenviar código</button>
        <button class="btn pri" type="button" id="s-entrar" style="height:52px;padding:0 28px">Entrar e continuar →</button></div>`;
    } else {
      corpo = `<div style="display:flex;flex-direction:column;gap:8px"><label for="s-tel" style="font-size:14px;font-weight:600">Seu número com DDD</label>
        <div style="display:flex;gap:10px"><span style="height:52px;padding:0 16px;border-radius:14px;background:var(--bg);display:flex;align-items:center;font-weight:700">+55</span>
        <input id="s-tel" class="nome" type="tel" autocomplete="tel-national" style="height:52px;font-size:18px;flex:1" placeholder="21 99999-0000" value="${esc(form.telefone)}"></div>
        <span class="sub">Número de fora do Brasil? Digite com + e o código do país.</span></div>
      ${seguro}<button class="btn pri" type="button" id="s-enviar" style="height:52px;justify-content:center">Enviar código</button>`;
    }
    return moldura(caixaPasso("Entre no seu Telegram", "O leitor usa a sua conta para ler os canais que você já assina. O Telegram manda um código para o seu app.", corpo) +
      `<div><button class="btn" type="button" data-ir="1">← Voltar</button></div>`);
  }
  const nomes = [...new Set(Object.values(S.canais || {}))];
  corpo = `<div style="display:flex;flex-direction:column;gap:10px;font-size:15px">
    <div class="faixa ok">Planilha ligada</div>
    <div class="faixa ok">Telegram: ${esc(S.telegram.nome || "conectado")}</div>
    <div class="faixa ok">Lendo ${nomes.length} tipster(s): ${esc(nomes.join(", "))}</div></div>
    <p class="txt">Ao ligar, o leitor fica rodando sozinho sempre que o computador estiver ligado, e esta página vira o seu painel.</p>
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:10px">
      <button class="btn" type="button" data-ir="3">← Voltar aos canais</button>
      <button class="btn verde" type="button" id="s-concluir" style="height:52px;padding:0 28px;font-size:16px">Ligar o leitor</button></div>`;
  return moldura(caixaPasso("Tudo pronto", "Confira e ligue o leitor.", corpo));
}
function moldura(conteudo) {
  return `<div class="wrap" style="max-width:760px;gap:28px">
    <div class="marca"><div class="logo">${ICONE}</div><span style="font-family:'Space Grotesk',sans-serif;font-size:22px;font-weight:700">Leitor de Tips</span></div>
    ${barraPassos()}${conteudo}
    <p class="sub" style="text-align:center">Travou? Tire um print desta tela e mande para quem te passou o kit.</p></div>`;
}
async function carregarSetup() {
  try { S = await api("/api/setup/estado"); } catch (e) { return; }
  if (S.modo !== "setup") { if (ligando) location.reload(); return; }
}
async function irPara(n) {
  passo = n;
  if (n === 3 && !dialogos) {
    desenhar();
    const r = await api("/api/dialogos");
    if (!r.ok) { toast(r.erro || "Não consegui buscar os canais."); passo = 2; desenhar(); return; }
    dialogos = r.dialogos; escolha = {...r.ligados}; termo = "";
  }
  desenhar();
}
async function acaoSetup(el) {
  if (ocupado) return;
  const id = el.id;
  if (el.dataset.ir) { await carregarSetup(); return irPara(+el.dataset.ir); }
  const seg = async (rota, corpo, msgOk) => {
    ocupado = true; const txt = el.textContent; el.disabled = true; el.textContent = "Aguarde…";
    let r; try { r = await api(rota, corpo); } catch (e) { r = {ok: false, erro: "Sem resposta do leitor. A janela do Terminal ainda está aberta?"}; }
    ocupado = false; el.disabled = false; el.textContent = txt;
    if (!r.ok) toast(r.erro || "Deu erro."); else if (msgOk) toast(msgOk);
    await carregarSetup(); return r;
  };
  if (id === "s-criar") { await seg("/api/setup/planilha", {acao: "criar"}); acompanhar(); desenhar(); }
  if (id === "s-testar") { form.url = $("#s-url").value; const r = await seg("/api/setup/planilha", {acao: "url", url: form.url}, "A planilha respondeu."); if (r.ok) return irPara(2); desenhar(); }
  if (id === "s-enviar") { form.telefone = $("#s-tel").value; await seg("/api/setup/codigo", {telefone: form.telefone}, "Código enviado para o seu Telegram."); desenhar(); }
  if (id === "s-reenviar") { S.codigo_enviado = false; form.codigo = ""; desenhar(); }
  if (id === "s-entrar") { form.codigo = $("#s-codigo").value; const r = await seg("/api/setup/entrar", {codigo: form.codigo}); form.codigo = ""; if (r.ok && !r.precisa_senha) return irPara(3); desenhar(); }
  if (id === "s-senha-ok") { const senha = $("#s-senha").value; $("#s-senha").value = ""; const r = await seg("/api/setup/entrar", {senha}); if (r.ok) return irPara(3); desenhar(); }
  if (id === "s-sair") { await seg("/api/setup/sair", {}); dialogos = null; desenhar(); }
  if (id === "s-concluir") {
    const r = await seg("/api/setup/concluir", {});
    if (r.ok) { ligando = true; desenhar(); esperarPainel(); } else desenhar();
  }
}
function acompanhar() {
  clearInterval(acompanhar.t);
  acompanhar.t = setInterval(async () => {
    await carregarSetup();
    if (!S.trabalho || S.trabalho.estado !== "andando") clearInterval(acompanhar.t);
    if (passo === 1) desenhar();
  }, 1500);
}
function esperarPainel() {
  const t = setInterval(async () => {
    try { const r = await api("/api/setup/estado"); if (r.modo === "painel") { clearInterval(t); location.hash = ""; location.reload(); } } catch (e) { /* o leitor ainda está ligando */ }
  }, 2000);
}

async function iniciar() {
  let r = null;
  try { r = await api("/api/setup/estado"); } catch (e) { /* sem resposta */ }
  if (r && r.modo === "setup") { MODO = "setup"; S = r; passo = passoInicial(); if (S.trabalho && S.trabalho.estado === "andando") acompanhar(); return irPara(passo); }
  atualizar(); setInterval(atualizar, 15000);
  if (location.hash === "#canais") window.dispatchEvent(new HashChangeEvent("hashchange"));
}
iniciar();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- envio
def enviar(cfg, payload):
    if cfg.get("sheet_id"):
        return gravar_direto(cfg, payload)
    payload = dict(payload, token=cfg["token"])
    req = urllib.request.Request(
        cfg["url"],
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


# ---------------------------------------------------------------- telegram
def cliente(cfg):
    from telethon import TelegramClient

    return TelegramClient(SESSION, int(cfg["api_id"]), cfg["api_hash"])


async def processar(cfg, estado, chat_id, msg, client=None):
    texto = (msg.message or "").strip()
    tipster = cfg["canais"].get(str(chat_id))
    if not tipster or (not texto and not msg.photo):
        if tipster:  # figurinha, enquete etc.: marca como vista para não buscar de novo
            estado[str(chat_id)] = max(int(estado.get(str(chat_id), 0)), msg.id)
            save(STATE, estado)
        return
    chat = getattr(msg.chat, "title", None) or getattr(msg.chat, "first_name", "") or str(chat_id)
    quando = msg.date.replace(tzinfo=timezone.utc).astimezone(TZ)
    loop = asyncio.get_running_loop()
    if texto and not msg.photo and STAKE_SOZINHA.match(texto):  # "1 unidade": completa a tip que esperava a stake
        if await loop.run_in_executor(None, aplicar_stake, cfg, chat_id, msg, texto, quando):
            estado[str(chat_id)] = max(int(estado.get(str(chat_id), 0)), msg.id)
            save(STATE, estado)
            return
    race = await tip_race(cfg, chat_id, msg, texto, quando, client, tipster) if texto and RACE_RE.search(texto) else None
    if race:
        tips, texto = race
    else:
        tips = parse(tipster, texto, quando) if texto else []
    foto = None
    if not tips and msg.photo and client is not None:
        lido = ""
        try:
            foto, lido = await ler_foto(client, msg, tipster)
        except Exception as e:
            log(f"erro ao ler foto de {tipster} #{msg.id}: {e}")
        if lido:
            tips = parse_print(lido, texto, quando)
        if not tips and foto:
            tips = await asyncio.get_running_loop().run_in_executor(None, ia_extrair, cfg, texto, quando, foto)
        if lido:
            texto = (texto + "\n" if texto else "") + "[print] " + lido.replace("\n", " | ")
    elif not tips and len(texto) >= 15:
        tips = await asyncio.get_running_loop().run_in_executor(None, ia_extrair, cfg, texto, quando, None)
    if not texto:
        texto = "[foto sem texto legível]"
    envios = []
    for n, tip in enumerate(tips or [None]):
        quem = tipster
        pend = obs = None
        if tip:
            pend, obs = tip.pop("_pend", None), tip.pop("_obs", None)
            quem = tip.pop("tipster", tipster)
            # Data e Hora = quando a tip CHEGOU, no horário de Brasília (cada tipster escreve
            # o horário do jogo num fuso diferente; o horário de chegada é sempre comparável)
            tip["data"] = quando.strftime("%Y-%m-%d")
            tip["hora"] = quando.strftime("%H:%M")
        envios.append(({
            "chat_id": str(chat_id),
            "msg_id": msg.id if n == 0 else f"{msg.id}-{n + 1}",
            "chat": chat,
            "tipster": quem,
            "date": quando.isoformat(),
            "text": texto[:4000],
            "tip": tip,
            "obs": obs,
            "origem": "Telegram (IA)" if tip and tip.pop("_ia", False) else "Telegram",
        }, pend))
    for payload, pend in envios:
        for tentativa in range(5):
            try:
                r = enviar(cfg, payload)
                log(f"{payload['tipster']} #{payload['msg_id']}: {r.get('status') or r}")
                STATUS["planilha"] = {"ok": True, "quando": _agora_txt()}
                registrar_tip(payload, str(r.get("status") or ""))
                achou = re.search(r"linha (\d+)", str(r.get("status") or ""))
                if pend and pend.get("fila") and achou:  # a stake ainda vai chegar
                    guardar_pendente(chat_id, payload["msg_id"], quando, int(achou.group(1)),
                                     payload["tip"].get("jogo", ""), pend.get("obs_base") or OBS_BASE)
                break
            except Exception as e:
                log(f"falha ao enviar {tipster} #{msg.id} (tentativa {tentativa + 1}): {e}")
                STATUS["planilha"] = {"ok": False, "quando": _agora_txt(), "erro": str(e)[:200]}
                await asyncio.sleep(10 * (tentativa + 1))
        else:
            aviso(f"Não consegui gravar uma mensagem de {tipster} na planilha. Tento de novo em 10 min.", "erro")
            return  # não avança o marcador; tenta de novo na próxima vez
    estado[str(chat_id)] = max(int(estado.get(str(chat_id), 0)), msg.id)
    save(STATE, estado)


async def rodar():
    from telethon import events

    cfg = load(CONFIG, None)
    if not cfg or not cfg.get("canais"):
        sys.exit("Configure primeiro (configurar) e ligue pelo menos um canal (canal).")
    estado = load(STATE, {})
    client = cliente(cfg)
    await client.connect()
    if not await client.is_user_authorized():
        sys.exit("Sessão do Telegram não está logada. Rode: python3 tipbot.py entrar")
    trava = asyncio.Lock()  # uma mensagem por vez: a busca periódica e a escuta não lançam a mesma tip duas vezes

    async def uma(cid, msg):
        async with trava:
            if msg.id <= int(estado.get(str(cid), 0)):
                return False  # já lançada
            await processar(cfg, estado, cid, msg, client)
            return True

    async def sincronizar():
        """Busca tudo que chegou depois da última mensagem lançada de cada canal.
        Cobre o computador desligado, a tampa fechada e a internet que caiu. Devolve quantas buscou."""
        n = 0
        for c in list(cfg["canais"]):  # lê sempre da configuração: o painel pode ter mudado os canais
            cid = int(c)
            ultimo = int(estado.get(str(cid), 0))
            if ultimo == 0:
                msgs = await client.get_messages(cid, limit=1)  # primeira vez: só marca o ponto de partida
                if msgs:
                    estado[str(cid)] = msgs[0].id
                    save(STATE, estado)
                continue
            async for msg in client.iter_messages(cid, min_id=ultimo, reverse=True):
                if await uma(cid, msg):
                    n += 1
        return n

    # 1) busca o que chegou enquanto estava desligado
    n = await sincronizar()
    aviso("Leitor ligado." + (f" Busquei {n} mensagem(ns) que chegaram com ele desligado." if n else ""), "ok")

    # 2) fica escutando (todos os chats; só os canais ligados contam, assim o painel muda canais sem reiniciar)
    @client.on(events.NewMessage())
    async def nova(event):
        if str(event.chat_id) in cfg["canais"]:
            await uma(event.chat_id, event.message)

    # painel no navegador (só neste computador)
    PAINEL.update(loop=asyncio.get_running_loop(), client=client, cfg=cfg, estado=estado)
    try:
        iniciar_painel()
    except Exception as e:
        log(f"painel não abriu: {e}")

    # 3) a cada 10 min confere de novo se perdeu alguma (o computador dormiu, a internet caiu)
    #    e a cada 30 min procura o placar dos jogos que já acabaram
    async def ciclo():
        loop = asyncio.get_running_loop()
        n = 0
        from datetime import datetime, timedelta
        while True:
            if cfg.get("resultados", True) and n % 3 == 0:
                try:
                    feitos = await loop.run_in_executor(None, conferir_resultados, cfg)
                    if feitos:
                        log(f"resultados automáticos: {feitos} aposta(s) marcada(s)")
                except Exception as e:
                    log(f"erro ao conferir resultados: {e}")
                STATUS["proxima_conferencia"] = (datetime.now(TZ) + timedelta(minutes=30)).strftime("%H:%M")
            if n % 36 == 0:  # a cada 6 h só PROCURA atualização; instalar é sempre por clique no painel
                try:
                    await loop.run_in_executor(None, procurar_atualizacao, cfg)
                except Exception as e:
                    log(f"erro ao procurar atualização: {e}")
            await asyncio.sleep(600)
            n += 1
            if cfg.get("sheet_id"):
                try:
                    await loop.run_in_executor(None, ajustar_linhas, cfg["sheet_id"])
                except Exception as e:
                    log(f"não consegui ajustar as linhas dos tipsters: {e}")
            try:
                k = await sincronizar()
                if k:
                    aviso(f"Busquei {k} mensagem(ns) que tinham ficado para trás (o computador dormiu ou a internet caiu).", "ok")
            except Exception as e:
                log(f"erro na busca periódica: {e}")

    tarefa = asyncio.create_task(ciclo())  # noqa: F841 (guardar a referência mantém a tarefa viva)
    log(f"escutando {len(cfg['canais'])} canal(is): {', '.join(cfg['canais'].values())}")
    await client.run_until_disconnected()


async def exportar(desde):
    """Grava em ~/Documents/tipbot/historico.csv as mensagens dos canais ligados desde a data (AAAA-MM-DD).
    Não manda nada para a planilha. Usa uma cópia da sessão para não brigar com o leitor que está rodando."""
    import csv
    from datetime import datetime
    from telethon import TelegramClient

    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    inicio = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=TZ)
    copia = BASE / "sessao_export.session"
    shutil.copy2(SESSION + ".session", copia)
    client = TelegramClient(str(copia)[: -len(".session")], int(cfg["api_id"]), cfg["api_hash"])
    await client.connect()
    saida = Path.home() / "Documents" / "tipbot" / "historico.csv"
    total = 0
    with open(saida, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["tipster", "chat_id", "msg_id", "data", "resposta_a", "tem_imagem", "editada", "texto"])
        for cid, tipster in cfg["canais"].items():
            n = 0
            async for msg in client.iter_messages(int(cid), offset_date=inicio.astimezone(timezone.utc), reverse=True):
                quando = msg.date.replace(tzinfo=timezone.utc).astimezone(TZ)
                w.writerow([
                    tipster, cid, msg.id, quando.strftime("%Y-%m-%d %H:%M:%S"),
                    getattr(msg.reply_to, "reply_to_msg_id", "") if msg.reply_to else "",
                    "sim" if msg.media else "",
                    "sim" if msg.edit_date else "",
                    (msg.message or "").strip(),
                ])
                n += 1
            print(f"{tipster}: {n} mensagens")
            total += n
    await client.disconnect()
    copia.unlink(missing_ok=True)
    print(f"Pronto: {total} mensagens em {saida}")


async def fotos(desde, so_tipster=None):
    """Baixa as fotos dos canais ligados desde a data para ~/Documents/tipbot/fotos/
    (nome: data_tipster_msg.jpg) e grava fotos.csv com o texto que acompanha cada foto."""
    import csv
    from datetime import datetime
    from telethon import TelegramClient

    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    inicio = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=TZ)
    copia = BASE / "sessao_fotos.session"
    shutil.copy2(SESSION + ".session", copia)
    client = TelegramClient(str(copia)[: -len(".session")], int(cfg["api_id"]), cfg["api_hash"])
    await client.connect()
    pasta = Path.home() / "Documents" / "tipbot" / "fotos"
    pasta.mkdir(parents=True, exist_ok=True)
    total = 0
    with open(pasta / "fotos.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["arquivo", "tipster", "chat_id", "msg_id", "data", "texto"])
        for cid, tipster in cfg["canais"].items():
            if so_tipster and tipster.lower() != so_tipster.lower():
                continue
            n = 0
            async for msg in client.iter_messages(int(cid), offset_date=inicio.astimezone(timezone.utc), reverse=True):
                if not msg.photo:
                    continue
                quando = msg.date.replace(tzinfo=timezone.utc).astimezone(TZ)
                nome = f"{quando:%Y%m%d_%H%M}_{tipster.replace(' ', '')}_{msg.id}.jpg"
                await client.download_media(msg, file=str(pasta / nome))
                w.writerow([nome, tipster, cid, msg.id, quando.strftime("%Y-%m-%d %H:%M:%S"), (msg.message or "").strip()])
                n += 1
            print(f"{tipster}: {n} fotos")
            total += n
    await client.disconnect()
    copia.unlink(missing_ok=True)
    print(f"Pronto: {total} fotos em {pasta}")


def kit_padrao():
    """Chaves que o Pedro já deixou no kit (kit.json ao lado do programa ou em ~/.tipbot)."""
    for p in (Path(__file__).resolve().parent / "kit.json", BASE / "kit.json"):
        k = load(p, None)
        if k:
            return {c: v for c, v in k.items() if v not in ("", None)}
    return {}


def url_ok(u):
    return u.startswith("https://script.google.com/") and u.rstrip("/").endswith("/exec")


async def assistente():
    """Configuração guiada: planilha, login no Telegram, escolha dos canais e instalação."""
    from telethon import TelegramClient
    cfg = load(CONFIG, {})
    kit = kit_padrao()
    for c in ("api_id", "api_hash", "claude_key"):
        if kit.get(c) and not cfg.get(c):
            cfg[c] = kit[c]
    print("\n=== Leitor de tips: configuração ===\n")

    if cfg.get("api_id") and cfg.get("api_hash"):
        print("1) Chave do Telegram: já vem no kit. ✓")
    else:
        print("1) Chave do Telegram (my.telegram.org > API development tools).")
        cfg["api_id"] = input(f"   api_id [{cfg.get('api_id', '')}]: ").strip() or cfg.get("api_id")
        h = input("   api_hash" + (" (Enter mantém o atual)" if cfg.get("api_hash") else "") + ": ").strip()
        if h:
            cfg["api_hash"] = h

    cfg.setdefault("token", secrets.token_urlsafe(24))
    cfg.setdefault("canais", {})
    receita = load(Path(__file__).resolve().parent / "modelo.json", None)
    usar_google = bool(kit.get("google_client") and receita)
    if usar_google and cfg.get("url") and not cfg.get("sheet_id"):
        print("\n   Você já usa uma planilha ligada pelo Apps Script.")
        usar_google = input("   Enter mantém ela; digite n para criar uma planilha nova pelo app: ").strip().lower() == "n"
    if usar_google:
        print("\n2) Sua planilha no Google.")
        if cfg.get("sheet_id") and GOOGLE.exists():
            print("   Você já tem uma:", link_planilha(cfg["sheet_id"]))
            if input("   Enter mantém essa; digite n para criar outra: ").strip().lower() != "n":
                receita = None
        if receita:
            if not GOOGLE.exists():
                print("   Vai abrir o navegador: entre na sua conta Google e clique em Continuar/Permitir.")
                print("   (O app só consegue mexer na planilha que ele mesmo criar. O resto do seu Drive fica fechado para ele.)")
                google_login(kit["google_client"])
            sid = criar_planilha(receita)
            cfg["sheet_id"] = sid
            cfg.pop("url", None)
            save(CONFIG, cfg)
            print("   Planilha criada no seu Google Drive. ✓")
            print("   ", link_planilha(sid))
            subprocess.run(["open", link_planilha(sid)], capture_output=True)
    else:
        print("\n2) Link da sua planilha: cole a URL do App da Web (começa com https://script.google.com e termina em /exec).")
        while True:
            u = input(f"   URL{' [Enter mantém a atual]' if cfg.get('url') else ''}: ").strip() or cfg.get("url", "")
            if not url_ok(u):
                print("   Esse link não é o do App da Web. Volte no Apps Script > Implantar > Gerenciar implantações e copie a URL que termina em /exec.")
                continue
            cfg["url"] = u
            save(CONFIG, cfg)
            print("   Testando a planilha...")
            try:
                r = testar(silencioso=True)
            except Exception as e:
                r = {"ok": False, "erro": str(e)}
            if r.get("ok"):
                print("   Planilha respondeu. ✓ (aparece 'Teste do leitor' na aba Entrada)")
                break
            if "token" in str(r.get("erro", "")):
                print("   A planilha já está ligada a outro leitor. No Apps Script: engrenagem > Propriedades do script > apague TOKEN e tente de novo.")
            else:
                print("   Não consegui falar com a planilha:", r.get("erro", r))
                print("   Confira se na implantação está 'Executar como: Eu' e 'Quem pode acessar: Qualquer pessoa'.")
            if input("   Tentar de novo? (Enter = sim, n = sair): ").strip().lower() == "n":
                return

    if cfg.get("claude_key"):
        print("\n3) Leitura por IA (formatos novos e prints): já vem no kit. ✓")
    else:
        print("\n3) Chave da IA (opcional, lê formatos novos e prints). Enter para pular.")
        k = input("   chave: ").strip()
        if k:
            cfg["claude_key"] = k
    save(CONFIG, cfg)

    # se o leitor já estiver rodando sozinho, ele prende a sessão do Telegram ("database is locked"):
    # para ele agora; no fim o passo 7 liga de novo
    plist = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    if plist.exists():
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        import time
        time.sleep(2)
    print("\n4) Login no Telegram: digite o telefone com +55 e o código que chegar no app do Telegram.")
    client = TelegramClient(SESSION, int(cfg["api_id"]), cfg["api_hash"])
    await client.start()
    canais = []
    async for d in client.iter_dialogs(limit=300):
        if d.is_channel or d.is_group:
            canais.append(d)
    # canais de transmissão (onde tipster costuma postar) primeiro, grupos de conversa depois
    canais.sort(key=lambda d: not getattr(d.entity, "broadcast", False))
    numerados = list(enumerate(canais, 1))

    def mostra(lista):
        for i, d in lista:
            tipo = "" if getattr(d.entity, "broadcast", False) else "  (grupo)"
            marca = f"  <- {cfg['canais'][str(d.id)]}" if str(d.id) in cfg["canais"] else ""
            print(f"   {i:>3}  {d.name}{tipo}{marca}")

    def nome_curto(s):
        # tira emoji e símbolos, que ficam feios no Painel e nos gráficos
        s = re.sub(r"[^\w\s&.\-+']", " ", s)
        return re.sub(r"\s+", " ", s).strip()[:30] or s

    print("\n5) Escolha os canais dos tipsters:\n")
    mostra(numerados)
    print("\n   Digite os NÚMEROS dos canais dos tipsters, pode ser vários de uma vez (ex.: 1, 5, 12).")
    print("   Para procurar um canal, digite parte do nome (ex.: tips).")
    print("   Já marcado por engano? Digite o número com um menos na frente (ex.: -5) para tirar.")
    while True:
        n = input("\n   Números ou busca (Enter vazio = terminei): ").strip()
        if not n:
            break
        # "-5": desmarcar
        m = re.fullmatch(r"-\s*(\d+)", n)
        if m:
            k = int(m.group(1))
            if 1 <= k <= len(canais) and cfg["canais"].pop(str(canais[k - 1].id), None):
                print(f"   Tirei: {canais[k - 1].name}")
            else:
                print("   Esse número não estava marcado.")
            continue
        # "1 - Nome": número com o nome junto
        m = re.fullmatch(r"(\d+)\s*[-–:=]\s*(.+)", n)
        if m:
            escolhas, nome_dado = [int(m.group(1))], m.group(2).strip()
        elif re.fullmatch(r"[\d\s,;]+", n):
            escolhas, nome_dado = [int(x) for x in re.findall(r"\d+", n)], None
        else:
            achados = [(i, d) for i, d in numerados if n.lower() in d.name.lower()]
            if achados:
                print(f"   Canais com '{n}':")
                mostra(achados)
            else:
                print(f"   Nenhum canal com '{n}' no nome.")
            continue
        for k in escolhas:
            if not 1 <= k <= len(canais):
                print(f"   {k}: não tem canal com esse número.")
                continue
            d = canais[k - 1]
            nome = nome_dado
            if not nome:
                sugestao = cfg["canais"].get(str(d.id)) or nome_curto(d.name)
                nome = input(f"   Nome na planilha para '{d.name}' (Enter = {sugestao}): ").strip() or sugestao
            cfg["canais"][str(d.id)] = nome
            print(f"   OK: {d.name} -> {nome}")
    if cfg["canais"]:
        print("\n   Tipsters escolhidos: " + ", ".join(sorted(set(cfg["canais"].values()))))
    save(CONFIG, cfg)
    await client.disconnect()

    nomes = sorted(set(cfg["canais"].values()))
    if nomes:
        print("\n6) Escrevendo os tipsters na planilha...")
        try:
            r = enviar(cfg, {"acao": "tipsters", "nomes": nomes})
            if r.get("ok"):
                print("   Aba Tipsters atualizada. ✓")
                if r.get("sobraram"):
                    print("   Não couberam (máximo 10):", ", ".join(r["sobraram"]))
            else:
                raise RuntimeError(r.get("erro", r))
        except Exception as e:
            print("   Não consegui escrever os nomes:", e)
            print("   Escreva à mão na aba Tipsters:", ", ".join(nomes))
    print("\n7) Deixando rodar sozinho...")
    instalar()
    print("\nTudo pronto. Falta só a aba Bancas: troque 'Casa 1 / Casa 2' pelas suas casas, moeda e saldo inicial.")


def chave_ia(chave):
    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    cfg["claude_key"] = chave
    save(CONFIG, cfg)
    print("Chave da IA salva. Rode 'instalar' para o leitor passar a usar.")


# ---------------------------------------------------------------- comandos
def configurar():
    cfg = load(CONFIG, {})
    print("Pegue api_id e api_hash em https://my.telegram.org > API development tools.")
    cfg["api_id"] = input(f"api_id [{cfg.get('api_id', '')}]: ").strip() or cfg.get("api_id")
    h = input("api_hash (deixe vazio para manter): ").strip()
    if h:
        cfg["api_hash"] = h
    u = input(f"URL do receptor da planilha [{cfg.get('url', '')}]: ").strip()
    if u:
        cfg["url"] = u
    cfg.setdefault("token", secrets.token_urlsafe(24))
    cfg.setdefault("canais", {})
    save(CONFIG, cfg)
    print("\nSalvo em ~/.tipbot/config.json")
    print("Token do receptor (cole em Apps Script > Configurações do projeto > Propriedades do script, nome TOKEN):")
    print(cfg["token"])


async def entrar():
    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    client = cliente(cfg)
    await client.start()  # pede telefone e o código que chega no app do Telegram
    me = await client.get_me()
    print(f"Logado como {me.first_name}.")
    await client.disconnect()


async def listar():
    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    client = cliente(cfg)
    await client.connect()
    async for d in client.iter_dialogs(limit=300):
        marca = f"  <- {cfg['canais'][str(d.id)]}" if str(d.id) in cfg.get("canais", {}) else ""
        print(f"{d.id:>16}  {d.name}{marca}")
    await client.disconnect()


def canal(cid, tipster):
    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    cfg.setdefault("canais", {})[str(int(cid))] = tipster
    save(CONFIG, cfg)
    print(f"Canal {cid} ligado a {tipster}.")


def tirar(nome):
    """Para de ler os canais ligados a este tipster (ex.: tirar "La Casa")."""
    cfg = load(CONFIG, {})
    alvo = nome.strip().lower()
    fora = [c for c, t in cfg.get("canais", {}).items() if t.strip().lower() == alvo]
    for c in fora:
        cfg["canais"].pop(c)
    save(CONFIG, cfg)
    if fora:
        print(f"Pronto: {len(fora)} canal(is) de '{nome}' não serão mais lidos. Reinicie o leitor para valer.")
    else:
        print(f"Nenhum canal ligado a '{nome}'. Tipsters ligados: " + ", ".join(sorted(set(cfg.get("canais", {}).values()))))


def testar(silencioso=False):
    cfg = load(CONFIG, None) or sys.exit("Rode configurar primeiro.")
    from datetime import datetime

    r = enviar(cfg, {
        "chat_id": "teste", "msg_id": int(datetime.now().timestamp()), "chat": "Teste do leitor",
        "tipster": "Teste", "date": datetime.now(TZ).isoformat(), "text": "Mensagem de teste", "tip": None,
    })
    if not silencioso:
        print("Resposta da planilha:", r)
    return r


def instalar(abrir=True):
    destino = BASE / "tipbot.py"
    if Path(__file__).resolve() != destino.resolve():
        shutil.copy2(__file__, destino)
    py = sys.executable
    plist = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array><string>{py}</string><string>{destino}</string><string>rodar</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{BASE}/launchd.log</string>
  <key>StandardErrorPath</key><string>{BASE}/launchd.log</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
    subprocess.run(["launchctl", "load", str(plist)], check=True)
    print("Instalado. Ele roda sozinho ao ligar o Mac. Log: ~/.tipbot/tipbot.log")
    if not abrir:
        return
    print("Abrindo o painel no navegador...")
    if not abrir_painel(esperar=40):
        print("Se o painel não abriu, rode depois: tipbot.py painel")


def desinstalar():
    plist = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
    plist.unlink(missing_ok=True)
    print("Desinstalado.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "configurar":
        configurar()
    elif cmd == "entrar":
        asyncio.run(entrar())
    elif cmd == "listar":
        asyncio.run(listar())
    elif cmd == "canal" and len(sys.argv) >= 4:
        canal(sys.argv[2], " ".join(sys.argv[3:]))
    elif cmd == "tirar" and len(sys.argv) >= 3:
        tirar(" ".join(sys.argv[2:]))
    elif cmd == "testar":
        testar()
    elif cmd == "rodar":
        asyncio.run(rodar())
    elif cmd == "exportar" and len(sys.argv) >= 3:
        asyncio.run(exportar(sys.argv[2]))
    elif cmd == "fotos" and len(sys.argv) >= 3:
        asyncio.run(fotos(sys.argv[2], " ".join(sys.argv[3:]) or None))
    elif cmd == "ocr" and len(sys.argv) >= 3:
        lido = ocr_imagem(sys.argv[2])
        print(lido or "(nada lido)")
        print("->", parse_print(lido, " ".join(sys.argv[3:]), __import__("datetime").datetime.now(TZ)))
    elif cmd == "configurar_web":
        configurar_web()
    elif cmd == "painel":
        abrir_painel(esperar=3)
    elif cmd == "resultados":
        n = conferir_resultados(load(CONFIG, {}), mostrar=True)
        print(f"{n} aposta(s) marcada(s).")
    elif cmd == "assistente":
        asyncio.run(assistente())
    elif cmd == "ia" and len(sys.argv) >= 3:
        chave_ia(sys.argv[2])
    elif cmd == "versao":
        print(VERSAO)
    elif cmd == "voltar":
        voltar_versao()
    elif cmd == "instalar":
        instalar()
    elif cmd == "desinstalar":
        desinstalar()
    else:
        print(__doc__)
