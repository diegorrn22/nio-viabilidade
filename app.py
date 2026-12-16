"""NIO Fibra / Infinity — viabilidade DFV + mapa/geolocalizador.

Cliente e vendedor (links separados, painéis separados):
- DFV real por CEP; nome da rua sempre (CEP único: busca CEP específico
  da rua e consulta o DFV nele; se só houver CEP genérico da cidade, o
  DFV agrega a cidade e NÃO confirma rua/número — não inventa via).
- Google Maps + foto da fachada (Street View) quando disponível, no
  verde e no vermelho.
- Trava Diego: número exato livre abre; CDOI/condomínio só abre se
  atender o próprio condomínio; CDOE só indica fachada vizinha com HP
  livre e distância real confirmada até 150m. Sem confirmação, não
  abre opção de jogar venda.
Deploy: gunicorn app:app (Render, mesmo link).
"""
import copy
import html
import math
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import json, os
import re
import time
import unicodedata
from collections import Counter
from urllib.parse import quote

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

DFV_URL = "https://nio-gc-tickets-production.up.railway.app/consultas/dfv/"
CDOE_URL = "https://nio-gc-tickets-production.up.railway.app/consultas/cdoe/"
WHATSAPP = "5521967008881"
STATS = Counter()
EVENTOS = []
LEADS = []
GEO_CACHE = {}
RUAS_CACHE = {}
RUAS_LOCK = threading.Lock()
VIACEP_CACHE = {}
DFV_CACHE = {}
DETALHE_CACHE = {}
RUAS_DISCO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ruas_cache.json")
try:
    with open(RUAS_DISCO, encoding="utf-8") as f:
        for _cep, _idx in json.load(f).items():
            if _idx.get("completo"):
                RUAS_CACHE[_cep] = _idx
except Exception:
    pass


def canal_de(fonte):
    f = str(fonte or "").strip().lower()
    if f.startswith("teste"):
        return "teste"
    return "vendedor" if f.startswith("vendedor") else "cliente"


def registrar(tipo, detalhe="", canal="cliente"):
    if canal == "teste":
        return
    STATS[(canal, tipo)] += 1
    EVENTOS.append({"t": int(time.time()), "tipo": tipo, "detalhe": detalhe, "canal": canal})
    del EVENTOS[:-500]


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).upper()
    s = re.sub(r"\b(RUA|R|AVENIDA|AV|ESTRADA|EST|TRAVESSA|TV|ALAMEDA|AL|RODOVIA|ROD|PRACA|PCA)\b\.?", " ", s)
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", s)).strip()


def consultar_dfv(cep: str) -> dict:
    # Cache 10 min por CEP: vendedor testando vários números da mesma
    # rua não espera o DFV de novo a cada consulta.
    hit = DFV_CACHE.get(cep)
    if hit and time.time() - hit[0] < 600:
        return copy.deepcopy(hit[1])
    out = _consultar_dfv_sem_cache(cep)
    if out.get("ok"):
        DFV_CACHE[cep] = (time.time(), copy.deepcopy(out))
    return out


def _consultar_dfv_sem_cache(cep: str) -> dict:
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
    r = s.get(DFV_URL, timeout=30)
    m = re.search(r'csrfmiddlewaretoken" value="([^"]+)"', r.text)
    if not m:
        return {"ok": False, "erro": "Não foi possível abrir a consulta."}
    r = s.post(DFV_URL, data={"csrfmiddlewaretoken": m.group(1), "cep": cep},
               headers={"Referer": DFV_URL}, timeout=60)
    texto = html.unescape(r.text)
    bubbles = re.findall(r'<div class="wpp-bubble">([\s\S]*?)</div>', texto)
    if not bubbles:
        return {"ok": True, "viavel": False, "detalhe": "Sem fachadas para este CEP.",
                "numeros": [], "cdoes": [], "todos_cdoes": [], "tipo_rota": "",
                "pode_proximidade": False, "hp_livres": None, "hp_fonte": "nao_registrado", "total_fachadas": None, "endereco": "", "bairro_cidade": ""}
    bruto = "\n".join(
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", b)).strip() for b in bubbles)
    bruto = bruto.replace("*", "")
    # ocupados vêm riscados no HTML; marca com ~~ antes de tirar as tags
    bruto_marcado = "\n".join(
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ",
               re.sub(r'<span[^>]*line-through[^>]*>([\s\S]*?)</span>', r"~~\1~~", b))).strip()
        for b in bubbles)

    def campo(rotulo):
        mm = re.search(rf"{re.escape(rotulo)}:\s*(.+?)(?=\s*[\U0001F300-\U0001FAFF]|\s*CDO\(s\)|\s*Perfil da Rota|$)", bruto)
        return mm.group(1).strip() if mm else ""

    numeros = []
    mm = re.search(r"Números Disponíveis[^:]*:\s*([\s\S]+)$", bruto_marcado)
    if mm:
        numeros = [n.strip() for n in mm.group(1).split(",") if n.strip()]
    livres = [n for n in numeros if not n.startswith("~~")]
    todos_cdoes = list(dict.fromkeys(re.findall(r"CDO[EI]-[A-Z0-9]+", bruto)))
    cdoes = todos_cdoes[:20]
    tem_cdoi = any(c.startswith("CDOI") for c in todos_cdoes)
    tem_cdoe = any(c.startswith("CDOE") for c in todos_cdoes)
    hp = re.search(r"Livres:\s*(\d+)", bruto)
    total_fach = re.search(r"Total de fachadas listadas:\s*(\d+)", bruto)
    classificacao = re.split(r"\s*[•|]\s*Faixa de Aprova", campo("Classificação"))[0].strip()
    faixa = re.split(r"\s*✅|\s*Total de fachadas", campo("Faixa de Aprovação"))[0].strip()
    return {
        "ok": True,
        "viavel": bool(livres),
        "endereco": campo("Endereço"),
        "bairro_cidade": campo("Bairro"),
        "classificacao": classificacao,
        "faixa_aprovacao": faixa,
        "total_fachadas": int(total_fach.group(1)) if total_fach else None,
        "numeros": livres,
        "cdoes": cdoes,
        "todos_cdoes": todos_cdoes,
        "tipo_rota": "CDOI" if tem_cdoi and not tem_cdoe else ("CDOE" if tem_cdoe and not tem_cdoi else ("MISTA" if cdoes else "")),
        "pode_proximidade": tem_cdoe and not tem_cdoi,
        # HP só é fato quando o DFV escreve "Livres: N". Sem isso,
        # números livres são outra métrica e não viram HP inventado.
        "hp_livres": int(hp.group(1)) if hp else None,
        "hp_fonte": "dfv_livres" if hp else "nao_registrado",
        "numeros_livres_total": len(livres),
        "resumo": bruto[:2000],
    }


def prioridade_divulgacao(d):
    """Inferência operacional rotulada, separada dos fatos DFV.

    Não libera venda nem proximidade: só ordena onde divulgar usando
    HP livre registrado, faixa/classificação e tipo de rota do DFV.
    CDOI/mista não entra como prioridade de rua porque condomínio só
    atende o próprio condomínio.
    """
    hp = d.get("hp_livres")
    texto = (str(d.get("classificacao", "")) + " " +
             str(d.get("faixa_aprovacao", ""))).upper()
    pontos = 0
    motivos = []
    if isinstance(hp, int):
        pontos += 3 if hp >= 100 else 2 if hp >= 30 else 1 if hp > 0 else 0
        motivos.append(f"HP livre DFV: {hp}")
    else:
        motivos.append("HP livre: não registrado")
    if "ALTO" in texto or "MAIOR QUE 70" in texto:
        pontos += 3; motivos.append("aprovação DFV alta")
    elif "50" in texto and "MENOR" not in texto:
        pontos += 2; motivos.append("aprovação DFV média/alta")
    elif texto.strip():
        motivos.append("aprovação DFV baixa/não alta")
    if d.get("tipo_rota") == "CDOE":
        pontos += 1; motivos.append("rota CDOE")
    elif d.get("tipo_rota") in ("CDOI", "MISTA"):
        pontos -= 2; motivos.append("CDOI/mista: não priorizar rua vizinha")
    nivel = "ALTA" if pontos >= 6 else "MEDIA" if pontos >= 3 else "BAIXA"
    return {"nivel_inferencia": nivel, "pontos": pontos, "motivos": motivos,
            "base": "fato DFV: HP/faixa/classificação/rota; nível é inferência"}


def viacep_cep(cep):
    if cep in VIACEP_CACHE:
        return VIACEP_CACHE[cep]
    try:
        r = requests.get(f"https://viacep.com.br/ws/{cep}/json/", timeout=5)
        d = r.json()
        out = d if isinstance(d, dict) and not d.get("erro") else {}
    except Exception:
        out = {}
    VIACEP_CACHE[cep] = out
    return out


def viacep_rua(uf, cidade, rua):
    """CEPs específicos da rua (CEP único -> achar o CEP da rua)."""
    if not (uf and cidade and rua):
        return []
    try:
        r = requests.get(
            f"https://viacep.com.br/ws/{quote(uf)}/{quote(cidade)}/{quote(rua)}/json/",
            timeout=6)
        d = r.json()
        if not isinstance(d, list):
            return []
        alvo = norm(rua)
        return [x for x in d if x.get("logradouro") and alvo and alvo in norm(x["logradouro"])][:8]
    except Exception:
        return []


def geocodificar(consulta, numero="", rua="", cidade=""):
    """Geolocalizador (OSM/Nominatim) VALIDADO.

    preciso=True SÓ se a base tem o número exato NA MESMA rua e cidade.
    Número igual em outra rua/cidade NÃO confirma nada (era a causa de
    distância errada: 850m reais aparecendo como ~200m). Sem rua
    conferindo, devolve None: mapa/foto pelo endereço digitado, sem
    coordenada inventada. Centro da rua nunca confirma 150m."""
    if not consulta:
        return None
    chave = (consulta, str(numero), norm(rua), norm(cidade))
    if chave in GEO_CACHE:
        return GEO_CACHE[chave]
    out = None
    try:
        r = requests.get("https://nominatim.openstreetmap.org/search",
                         params={"format": "json", "limit": 5, "addressdetails": 1, "q": consulta},
                         headers={"User-Agent": "InfinityNIO-viabilidade/1.0"}, timeout=4)
        rua_n, cidade_n = norm(rua), norm(cidade)
        melhor = None
        for item in r.json() or []:
            end = item.get("address") or {}
            hn = str(end.get("house_number", ""))
            via = norm(end.get("road") or end.get("pedestrian") or end.get("path") or "")
            cid = norm(end.get("city") or end.get("town") or end.get("municipality") or end.get("village") or "")
            rua_ok = bool(rua_n and via and (rua_n in via or via in rua_n))
            cidade_ok = bool(not cidade_n or (cid and (cidade_n in cid or cid in cidade_n)))
            if rua and not rua_ok:
                continue
            if not cidade_ok:
                continue
            cand = {"lat": float(item["lat"]), "lon": float(item["lon"]),
                    "preciso": bool(numero and hn == str(numero) and rua_ok and cidade_ok),
                    "numero_base": hn, "rua_base": via, "cidade_base": cid,
                    "consulta": consulta}
            if cand["preciso"]:
                melhor = cand
                break
            if melhor is None:
                melhor = cand
        out = melhor
    except Exception:
        out = None
    GEO_CACHE[chave] = out
    return out


def haversine_m(a, b):
    R = 6371000
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp = math.radians(b["lat"] - a["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * R * math.asin(math.sqrt(h))))


def _texto_pagina(t):
    return re.sub(r"\s+", " ", html.unescape(
        re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<[^>]+>", " ", t))).strip()


def _sessao_cdoe():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
    r = s.get(CDOE_URL, timeout=30)
    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', r.text)
    return s, (m.group(1) if m else "")


def _ruas_do_codigo(sessao, token, codigo, uf, cidade_norm):
    """Um código CDO -> ruas com fachada nessa cidade (sem inventar)."""
    try:
        r = sessao.post(CDOE_URL, data={"csrfmiddlewaretoken": token, "codigo": codigo,
                                        "uf": uf, "cidade": cidade_norm},
                        headers={"Referer": CDOE_URL}, timeout=12)
    except requests.RequestException:
        return []
    t = html.unescape(r.text)
    achadas = []
    # passo de escolha de rua: botões rua_idx
    for idx, nome, bairro, fach in re.findall(
            r'name="rua_idx" value="(\d+)"[\s\S]*?<strong>([^<]+)</strong>\s*— CEP [\d-]+ — ([^(]+)\((\d+) fachada', t):
        achadas.append({"rua": nome.strip(), "bairro": bairro.strip(),
                        "fachadas": int(fach), "codigo": codigo, "rua_idx": idx})
    if achadas:
        return achadas
    # resultado direto da rua
    txt = _texto_pagina(t)
    m = re.search(r"Endereço:\s*(.+?)\s*📮 CEP:\s*[\d-]+\s*🏙️ Bairro:\s*(.+?)\s*\|", txt)
    if m:
        fach = re.search(r"Total de fachadas:\s*(\d+)", txt)
        achadas.append({"rua": m.group(1).strip(), "bairro": m.group(2).strip(),
                        "fachadas": int(fach.group(1)) if fach else 0,
                        "codigo": codigo, "rua_idx": ""})
    return achadas


def _varrer_ruas(cep, uf, cidade, codigos):
    cidade_norm = norm(cidade)
    with RUAS_LOCK:
        idx = RUAS_CACHE[cep]
    sessao, token = _sessao_cdoe()
    # sessões separadas por thread, mesmo token/cookies
    cookies = sessao.cookies.get_dict()

    def trabalho(codigo):
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
        s.cookies.update(cookies)
        return _ruas_do_codigo(s, token, codigo, uf, cidade_norm)

    with ThreadPoolExecutor(max_workers=48) as ex:
        for fut in as_completed([ex.submit(trabalho, c) for c in codigos]):
            achadas = fut.result()
            with RUAS_LOCK:
                idx["processados"] += 1
                for a in achadas:
                    chave = norm(a["rua"])
                    rua = idx["ruas"].setdefault(chave, {
                        "rua": a["rua"].title(), "bairro": a["bairro"].title(),
                        "fachadas": 0, "rotas": []})
                    rua["fachadas"] += a["fachadas"]
                    if not any(r["codigo"] == a["codigo"] for r in rua["rotas"]):
                        rua["rotas"].append({"codigo": a["codigo"], "rua_idx": a["rua_idx"]})
    with RUAS_LOCK:
        idx["completo"] = True
        idx["atualizado"] = int(time.time())
        try:
            with open(RUAS_DISCO, "w", encoding="utf-8") as f:
                json.dump({c: i for c, i in RUAS_CACHE.items() if i.get("completo")}, f)
        except Exception:
            pass


def indice_ruas(cep, uf, cidade):
    """Índice progressivo das ruas com viabilidade (DFV/CDOE) do CEP único."""
    agora = int(time.time())
    with RUAS_LOCK:
        idx = RUAS_CACHE.get(cep)
        if idx and (not idx["completo"] or agora - idx["atualizado"] < 6 * 3600):
            return idx
    dfv = consultar_dfv(f"{cep[:5]}-{cep[5:]}")
    codigos = dfv.get("todos_cdoes") or []
    with RUAS_LOCK:
        idx = {"cep": cep, "cidade": cidade, "uf": uf, "ruas": {},
               "total_codigos": len(codigos), "processados": 0,
               "completo": not codigos, "atualizado": agora,
               "classificacao": dfv.get("classificacao", ""),
               "faixa_aprovacao": dfv.get("faixa_aprovacao", ""),
               "hp_livres": dfv.get("hp_livres", 0)}
        RUAS_CACHE[cep] = idx
    if codigos:
        threading.Thread(target=_varrer_ruas, args=(cep, uf, cidade, codigos),
                         daemon=True).start()
    return idx


def _num_int(n):
    m = re.match(r"(\d+)", str(n or ""))
    return int(m.group(1)) if m else None


def _ordenar_numeros(numeros):
    return sorted(dict.fromkeys(numeros),
                  key=lambda n: (_num_int(n) is None, _num_int(n) or 0, str(n)))


def _numeros_de_rota(codigo, rua_idx, uf, cidade_norm, cookies, token):
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
    s.cookies.update(cookies)
    data = {"csrfmiddlewaretoken": token, "codigo": codigo,
            "uf": uf, "cidade": cidade_norm}
    if rua_idx:
        data["rua_idx"] = rua_idx
    try:
        r = s.post(CDOE_URL, data=data, headers={"Referer": CDOE_URL}, timeout=12)
    except requests.RequestException:
        return []
    t = html.unescape(r.text)
    marcado = re.sub(r'<span[^>]*line-through[^>]*>([\s\S]*?)</span>', r"~~\1~~", t)
    txt = _texto_pagina(marcado)
    m = re.search(r"Números Disponíveis[^:]*:\s*(.+?)(?:Nova consulta|$)", txt)
    if not m:
        return []
    return _ordenar_numeros(
        [n.strip() for n in m.group(1).split(",")
         if n.strip() and not n.strip().startswith("~~")])


def detalhe_por_codigos(codigos, uf, cidade, rua):
    """CEP normal: números livres de cada CDOE que atende essa rua."""
    if not (codigos and uf and cidade and rua):
        return []
    chave = (tuple(codigos[:20]), uf, norm(cidade), norm(rua))
    hit = DETALHE_CACHE.get(chave)
    if hit and time.time() - hit[0] < 600:
        return copy.deepcopy(hit[1])
    sessao, token = _sessao_cdoe()
    cookies = sessao.cookies.get_dict()
    cidade_norm = norm(cidade)
    alvo = norm(rua)

    def trabalho(codigo):
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
        s.cookies.update(cookies)
        achadas = _ruas_do_codigo(s, token, codigo, uf, cidade_norm)
        for a in achadas:
            if norm(a["rua"]) == alvo or alvo in norm(a["rua"]):
                nums = _numeros_de_rota(codigo, a["rua_idx"], uf,
                                        cidade_norm, cookies, token)
                return {"codigo": codigo, "numeros": nums} if nums else None
        return None

    detalhe = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        for item in ex.map(trabalho, codigos[:20]):
            if item:
                detalhe.append(item)
    DETALHE_CACHE[chave] = (time.time(), copy.deepcopy(detalhe))
    return detalhe


def numeros_da_rua(idx, rua):
    """Números livres da rua escolhida, por CDOE, consultando as rotas dela."""
    entrada = idx["ruas"].get(norm(rua))
    if not entrada:
        return [], [], []
    sessao, token = _sessao_cdoe()
    cookies = sessao.cookies.get_dict()
    cidade_norm = norm(idx["cidade"])

    def trabalho(rota):
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
        s.cookies.update(cookies)
        data = {"csrfmiddlewaretoken": token, "codigo": rota["codigo"],
                "uf": idx["uf"], "cidade": cidade_norm}
        if rota["rua_idx"]:
            data["rua_idx"] = rota["rua_idx"]
        try:
            r = s.post(CDOE_URL, data=data, headers={"Referer": CDOE_URL}, timeout=12)
        except requests.RequestException:
            return rota["codigo"], []
        t = html.unescape(r.text)
        marcado = re.sub(r'<span[^>]*line-through[^>]*>([\s\S]*?)</span>', r"~~\1~~", t)
        txt = _texto_pagina(marcado)
        m = re.search(r"Números Disponíveis[^:]*:\s*(.+?)(?:Nova consulta|$)", txt)
        if not m:
            return rota["codigo"], []
        return rota["codigo"], [n.strip() for n in m.group(1).split(",") if n.strip()]

    rotas = entrada["rotas"][:60]
    detalhe = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        for codigo, lista in ex.map(trabalho, rotas):
            livres_rota = _ordenar_numeros(
                [n for n in lista if not n.startswith("~~")])
            if livres_rota:
                detalhe.append({"codigo": codigo, "numeros": livres_rota})
    livres = _ordenar_numeros(
        [n for d in detalhe for n in d["numeros"]])
    return livres, [d["codigo"] for d in detalhe], detalhe


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/ruas")
def api_ruas():
    cep = re.sub(r"\D", "", request.args.get("cep", ""))
    if len(cep) != 8:
        return jsonify(ok=False, erro="CEP inválido."), 400
    base = viacep_cep(cep)
    if base.get("logradouro"):
        return jsonify(ok=True, cep_unico=False, ruas=[], completo=True)
    cidade = base.get("localidade", "")
    uf = base.get("uf", "")
    if not cidade or not uf:
        return jsonify(ok=True, cep_unico=True, ruas=[], completo=True,
                       detalhe="Cidade não identificada pelo CEP.")
    try:
        idx = indice_ruas(cep, uf, cidade)
    except requests.RequestException:
        return jsonify(ok=False, erro="Consulta indisponível no momento."), 502
    with RUAS_LOCK:
        ruas = sorted(
            ({"rua": r["rua"], "bairro": r["bairro"], "fachadas": r["fachadas"]}
             for r in idx["ruas"].values()),
            key=lambda r: (-r["fachadas"], r["rua"]))
        return jsonify(ok=True, cep_unico=True, cidade=cidade, uf=uf, ruas=ruas,
                       completo=idx["completo"], processados=idx["processados"],
                       total_codigos=idx["total_codigos"],
                       classificacao=idx.get("classificacao", ""),
                       faixa_aprovacao=idx.get("faixa_aprovacao", ""),
                       hp_livres=idx.get("hp_livres"),
                       prioridade_divulgacao=prioridade_divulgacao(idx),
                       nota="ruas ordenadas por fachadas DFV/CDOE; fachada não é HP livre")


@app.route("/api/viabilidade")
def api_viabilidade():
    cep = re.sub(r"\D", "", request.args.get("cep", ""))
    numero = re.sub(r"\D", "", request.args.get("numero", ""))
    rua = request.args.get("rua", "").strip()[:80]
    bairro = request.args.get("bairro", "").strip()[:60]
    cidade_uf = request.args.get("cidade", "").strip()[:60]
    if len(cep) != 8:
        if request.args.get("origem") == "site":
            registrar("erro_consulta", "cep_incompleto",
                      canal_de(request.args.get("fonte", "")))
        return jsonify(ok=False, erro="Confere o CEP: ele precisa ter 8 dígitos. "
                       "Isso não é falta de viabilidade, é só o CEP incompleto."), 400

    base = viacep_cep(cep)
    cidade = cidade_uf.split("/")[0].strip() or base.get("localidade", "")
    uf = (cidade_uf.split("/")[1].strip() if "/" in cidade_uf else "") or base.get("uf", "")
    rua_viacep = base.get("logradouro", "")
    cep_unico = not rua_viacep
    rua_final = rua or rua_viacep
    bairro_final = bairro or base.get("bairro", "")

    try:
        resultado = consultar_dfv(f"{cep[:5]}-{cep[5:]}")
        # Nome da rua: se a rua informada tem CEP específico diferente
        # (caso clássico do CEP único), a viabilidade é pelo DFV desse
        # CEP da rua, não pelo agregado da cidade.
        cep_consultado = cep
        if rua_final and (cep_unico or norm(rua_final) not in norm(resultado.get("endereco", ""))):
            achados = viacep_rua(uf, cidade, rua_final)
            melhor = None
            for item in achados:
                c2 = re.sub(r"\D", "", item.get("cep", ""))
                if len(c2) != 8 or c2 == cep:
                    continue
                r2 = consultar_dfv(f"{c2[:5]}-{c2[5:]}")
                if norm(rua_final) not in norm(r2.get("endereco", "")):
                    continue
                if numero and any(n.split()[0].strip(",") == numero for n in r2.get("numeros", [])):
                    melhor, cep_consultado = r2, c2
                    break
                if melhor is None and r2.get("numeros"):
                    melhor, cep_consultado = r2, c2
            if melhor is not None:
                resultado = melhor
                cep_unico = False
    except requests.RequestException:
        return jsonify(ok=False, erro="Consulta indisponível no momento."), 502

    resultado["cep_consultado"] = cep_consultado
    resultado["cep_unico"] = cep_unico
    resultado["rua"] = rua_final
    resultado["numero_na_lista"] = bool(numero) and any(
        n.split()[0].strip(",") == numero for n in resultado.get("numeros", []))
    rotas_detalhe = []
    if cep_unico and rua_final and cidade and uf:
        # CEP único: confirma pela rua no índice DFV/CDOE da cidade.
        try:
            idx = indice_ruas(cep, uf, cidade)
            entrada = idx["ruas"].get(norm(rua_final))
            resultado["ruas_completo"] = idx["completo"]
            if entrada:
                livres, codigos_rua, rotas_detalhe = numeros_da_rua(idx, rua_final)
                if livres:
                    resultado["endereco"] = entrada["rua"].upper()
                    resultado["bairro_cidade"] = f"{entrada['bairro']} | {cidade}/{uf}"
                    resultado["numeros"] = livres
                    resultado["cdoes"] = codigos_rua[:20]
                    so_cdoe = all(c.startswith("CDOE") for c in codigos_rua)
                    resultado["tipo_rota"] = "CDOE" if so_cdoe else "MISTA"
                    resultado["pode_proximidade"] = so_cdoe
                    resultado["numero_na_lista"] = bool(numero) and any(
                        n.split()[0].strip(",") == numero for n in livres)
                    resultado["viavel"] = bool(livres)
                    cep_unico = False
                    resultado["cep_unico"] = False
            elif idx["completo"]:
                resultado["motivo_bloqueio"] = (
                    "Essa rua não consta com fachada no DFV dessa cidade. "
                    "Escolha uma das ruas com viabilidade na lista ou confira o nome da rua.")
        except requests.RequestException:
            pass
    if cep_unico:
        # DFV de CEP genérico agrega a cidade: não confirma rua/número.
        resultado["numero_na_lista"] = False
        resultado["viavel"] = False
        resultado.setdefault("motivo_bloqueio", "")
        if not resultado["motivo_bloqueio"]:
            resultado["motivo_bloqueio"] = (
                "CEP único da cidade: escolha uma das ruas com viabilidade na lista "
                "acima (buscando no DFV) ou informe o nome da rua. Sem confirmar "
                "rua/número, não abre venda.")
    else:
        resultado.setdefault("motivo_bloqueio", "")

    # Mapa / foto da fachada (Street View quando disponível)
    endereco_busca = ", ".join(x for x in [
        f"{rua_final} {numero}".strip(), bairro_final,
        f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
    geo = geocodificar(endereco_busca, numero, rua_final, cidade)
    resultado["geo"] = geo
    resultado["endereco_busca"] = endereco_busca
    q = quote(endereco_busca)
    resultado["mapa_embed"] = f"https://maps.google.com/maps?q={q}&z=18&output=embed"
    resultado["mapa_url"] = f"https://www.google.com/maps/search/?api=1&query={q}"
    if geo:
        resultado["streetview_embed"] = (
            f"https://maps.google.com/maps?q=&layer=c&cbll={geo['lat']},{geo['lon']}"
            "&cbp=11,0,0,0,0&output=svembed")
        resultado["streetview_url"] = (
            f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={geo['lat']},{geo['lon']}")
    else:
        resultado["streetview_embed"] = ""
        resultado["streetview_url"] = resultado["mapa_url"]

    # CDOE(s) da rua sinalizadas + numerações com via + mais próxima da casa.
    # Simples pro cliente e pro vendedor: qual CDOE atende a rua, quais
    # números têm via e qual fachada está mais perto do número do cliente
    # (geolocalizador/Google Maps; distância só "confirmada" com número
    # exato na base dos dois lados — estimativa nunca libera venda).
    numeros_via = _ordenar_numeros(resultado.get("numeros", [])) if not cep_unico else []
    resultado["numeros_via"] = numeros_via
    if not rotas_detalhe and not cep_unico and resultado.get("cdoes"):
        try:
            rotas_detalhe = detalhe_por_codigos(
                resultado["cdoes"], uf, cidade, rua_final)
        except requests.RequestException:
            rotas_detalhe = []
    if not rotas_detalhe and not cep_unico and resultado.get("cdoes"):
        codigos = resultado["cdoes"]
        rotas_detalhe = [{"codigo": c,
                          "numeros": numeros_via if len(codigos) == 1 else []}
                         for c in codigos]
    alvo_num = int(numero) if numero else None
    cdoes_rua = []
    for rota in rotas_detalhe:
        nums = _ordenar_numeros(rota.get("numeros", []))
        prox = None
        if nums and alvo_num is not None:
            prox = min(nums, key=lambda n: (
                abs((_num_int(n) or 10 ** 9) - alvo_num),
                0 if (_num_int(n) or 0) % 2 == alvo_num % 2 else 1))
        elif nums:
            prox = nums[0]
        cdoes_rua.append({
            "codigo": rota["codigo"],
            "numeros": nums,
            "total_numeros": len(nums),
            "numero_mais_proximo": prox or "",
            "diferenca_numero": (abs(_num_int(prox) - alvo_num)
                                 if prox and alvo_num is not None
                                 and _num_int(prox) is not None else None),
            "distancia_m": None,
            "distancia_confirmada": False,
            "atende_numero": bool(numero) and any(
                n.split()[0].strip(",") == numero for n in nums),
        })
    # Distância pelo geolocalizador nas CDOEs candidatas mais perto pelo número
    if geo and alvo_num is not None and not resultado["numero_na_lista"]:
        candidatas = sorted(
            [c for c in cdoes_rua if c["numero_mais_proximo"]],
            key=lambda c: (c["diferenca_numero"] is None,
                           c["diferenca_numero"] or 0))[:5]

        def _dist_candidata(c):
            num_c = str(_num_int(c["numero_mais_proximo"]) or "")
            if not num_c or num_c == numero:
                return
            busca_c = ", ".join(x for x in [
                f"{rua_final} {num_c}".strip(), bairro_final,
                f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
            geo_c = geocodificar(busca_c, num_c, rua_final, cidade)
            # Só distância CONFIRMADA entra no sistema. Estimativa em
            # metros não é mostrada: foi o que fez 850m virar "200m".
            if geo_c and geo["preciso"] and geo_c["preciso"] and \
                    (geo_c["lat"], geo_c["lon"]) != (geo["lat"], geo["lon"]):
                c["distancia_m"] = haversine_m(geo, geo_c)
                c["distancia_confirmada"] = True

        with ThreadPoolExecutor(max_workers=5) as ex:
            list(ex.map(_dist_candidata, candidatas))
    cdoes_rua.sort(key=lambda c: (
        not c["atende_numero"],
        c["distancia_m"] if c["distancia_confirmada"] and c["distancia_m"] is not None
        else 10 ** 9,
        c["diferenca_numero"] if c["diferenca_numero"] is not None else 10 ** 9,
        c["codigo"]))
    resultado["cdoes_rua"] = cdoes_rua
    resultado["cdoe_mais_proxima"] = cdoes_rua[0] if cdoes_rua else {}
    resultado["tem_cdoe_rua"] = any(
        c["codigo"].startswith("CDOE") for c in cdoes_rua)

    # Fachada indicada: trava CDOI + 150m com distância confirmada
    resultado["fachada_indicada"] = ""
    resultado["fachada_candidata"] = ""
    resultado["fachadas_proximas"] = []
    resultado["distancia_m"] = None
    resultado["distancia_confirmada"] = False
    if resultado["numero_na_lista"]:
        resultado["fachada_indicada"] = numero
        resultado["distancia_m"] = 0
        resultado["distancia_confirmada"] = True
        resultado["motivo_bloqueio"] = ""
    elif not cep_unico and resultado.get("numeros") and numero:
        if not resultado.get("pode_proximidade"):
            resultado["motivo_bloqueio"] = (
                "CDOI/condomínio: só abre se atender o próprio condomínio; "
                "condomínio do lado não instala aqui."
                if resultado.get("tipo_rota") in ("CDOI", "MISTA")
                else "Rota não identificada como CDOE: conferir antes de indicar fachada vizinha.")
        else:
            alvo = int(numero)

            def dist_num(n):
                m = re.match(r"(\d+)", n)
                if not m:
                    return (10 ** 9, 9)
                v = int(m.group(1))
                return (abs(v - alvo), 0 if v % 2 == alvo % 2 else 1)

            ordenadas = sorted(resultado["numeros"], key=dist_num)
            proximas = [n for n in ordenadas if dist_num(n)[0] <= 150][:10]
            resultado["fachadas_proximas"] = proximas
            if not proximas:
                resultado["motivo_bloqueio"] = "Fachada livre acima de 150: não jogar venda."
            else:
                resultado["fachada_candidata"] = proximas[0]
                # Só indica com distância real confirmada pelo geolocalizador
                for cand in proximas[:3]:
                    num_c = re.match(r"(\d+)", cand).group(1)
                    busca_c = ", ".join(x for x in [
                        f"{rua_final} {num_c}".strip(), bairro_final,
                        f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
                    geo_c = geocodificar(busca_c, num_c, rua_final, cidade)
                    if geo and geo_c and geo["preciso"] and geo_c["preciso"]:
                        d_m = haversine_m(geo, geo_c)
                        resultado["distancia_m"] = d_m
                        resultado["distancia_confirmada"] = True
                        if d_m <= 150:
                            resultado["fachada_indicada"] = cand
                            resultado["motivo_bloqueio"] = ""
                        else:
                            resultado["motivo_bloqueio"] = f"Distância confirmada de {d_m}m, acima de 150m: não jogar venda."
                        break
                if not resultado["fachada_indicada"] and not resultado["distancia_confirmada"]:
                    resultado["motivo_bloqueio"] = (
                        "Fachada candidata até 150 pelo número, mas distância real não "
                        "confirmada pelo geolocalizador: confira no mapa/foto da fachada "
                        "antes de jogar. Sem confirmação, não abre automaticamente.")

    # Caminho pontinhos: trajeto da CDOE que atende a rua (fachada mais
    # perto dela; caixa física não tem coordenada no DFV) até a casa.
    # SÓ desenha caminho se geolocalizador confirmar os dois números
    # exatos E a distância real do trajeto for <=150m. Acima disso ou
    # sem confirmação: nenhum caminho longo/esquemático na tela.
    perto = resultado.get("cdoe_mais_proxima") or {}
    perto_codigo = perto.get("codigo", "")
    perto_num = str(_num_int(perto.get("numero_mais_proximo", "")) or "")
    pontos = []
    if geo and numero:
        pontos.append({"numero": numero, "tipo": "cliente",
                       "lat": geo["lat"], "lon": geo["lon"],
                       "preciso": geo["preciso"]})
    resultado["rota_caminho"] = []
    resultado["distancia_caminho_m"] = None
    resultado["distancia_caminho_confirmada"] = False
    resultado["caminho_liberado"] = False
    pt_cliente = pontos[0] if pontos else None
    pt_cdoe = None
    if (not resultado["numero_na_lista"] and perto_codigo.startswith("CDOE")
            and perto_num and perto_num != numero and rua_final):
        busca_c = ", ".join(x for x in [
            f"{rua_final} {perto_num}".strip(), bairro_final,
            f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
        geo_c = geocodificar(busca_c, perto_num, rua_final, cidade)
        if geo_c:
            pt_cdoe = {"numero": perto_num, "tipo": "cdoe",
                       "codigo": perto_codigo, "lat": geo_c["lat"],
                       "lon": geo_c["lon"], "preciso": geo_c["preciso"]}
    if pt_cliente and pt_cdoe:
        confirmado = bool(pt_cliente["preciso"] and pt_cdoe["preciso"])
        resultado["distancia_caminho_confirmada"] = confirmado
        if confirmado and (pt_cliente["lat"], pt_cliente["lon"]) != (pt_cdoe["lat"], pt_cdoe["lon"]):
            rota, dist_rota = [], None
            try:
                rr = requests.get(
                    "https://router.project-osrm.org/route/v1/foot/"
                    f"{pt_cdoe['lon']},{pt_cdoe['lat']};{pt_cliente['lon']},{pt_cliente['lat']}",
                    params={"overview": "full", "geometries": "geojson"}, timeout=5)
                rotas_osrm = rr.json().get("routes") or []
                if rotas_osrm:
                    dist_rota = int(round(rotas_osrm[0]["distance"]))
                    rota = [[c[1], c[0]] for c in rotas_osrm[0]["geometry"]["coordinates"]]
            except Exception:
                pass
            if dist_rota is None:
                dist_rota = haversine_m(pt_cliente, pt_cdoe)
                rota = [[pt_cdoe["lat"], pt_cdoe["lon"]],
                        [pt_cliente["lat"], pt_cliente["lon"]]]
            resultado["distancia_caminho_m"] = dist_rota
            if dist_rota <= 150:
                resultado["caminho_liberado"] = True
                resultado["rota_caminho"] = rota
                pontos.append(pt_cdoe)
                resultado["fachada_candidata"] = perto_num
                resultado["fachada_indicada"] = perto_num
                resultado["distancia_m"] = dist_rota
                resultado["distancia_confirmada"] = True
                resultado["motivo_bloqueio"] = ""
            else:
                resultado["motivo_bloqueio"] = (
                    f"CDOE {perto_codigo} a {dist_rota}m reais da casa, "
                    "acima de 150m: sem caminho e não jogar venda.")
        elif not confirmado:
            resultado["motivo_bloqueio"] = (
                "Distância real CDOE→casa não confirmada pelo geolocalizador "
                "(sem número exato dos dois lados): sem caminho e não abre "
                "automaticamente. Só libera com distância real até 150m.")
    resultado["pontos_mapa"] = pontos

    # Destaque fachada do cliente SEMPRE + plano B (fachada viável mais
    # perto + CDOE + cálculo fachada-via -> cliente) quando sem via.
    def _fachada_info(numero_f, codigo_f=""):
        end_f = ", ".join(x for x in [
            f"{rua_final} {numero_f}".strip(), bairro_final,
            f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
        geo_f = geocodificar(end_f, str(numero_f), rua_final, cidade) if numero_f else None
        q_f = quote(end_f)
        info = {"numero": str(numero_f or ""), "codigo": codigo_f,
                "endereco": end_f, "geo": geo_f,
                "mapa_embed": f"https://maps.google.com/maps?q={q_f}&z=19&output=embed",
                "mapa_url": f"https://www.google.com/maps/search/?api=1&query={q_f}",
                "streetview_embed": "", "streetview_url": ""}
        if geo_f:
            info["streetview_embed"] = (
                f"https://maps.google.com/maps?q=&layer=c&cbll={geo_f['lat']},{geo_f['lon']}"
                "&cbp=11,0,0,0,0&output=svembed")
            info["streetview_url"] = (
                f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={geo_f['lat']},{geo_f['lon']}")
        else:
            info["streetview_url"] = info["mapa_url"]
        return info
    resultado["fachada_cliente"] = _fachada_info(numero)
    resultado["fachada_via"] = {}
    if resultado["numero_na_lista"]:
        fv = dict(resultado["fachada_cliente"])
        fv["codigo"] = perto_codigo
        fv["distancia_m"] = 0
        fv["distancia_confirmada"] = True
        fv["distancia_tipo"] = "confirmada"
        resultado["fachada_via"] = fv
    elif perto_codigo.startswith("CDOE") and perto_num and perto_num != numero:
        fv = _fachada_info(perto_num, perto_codigo)
        # Cálculo fachada com via -> fachada do cliente
        if resultado.get("distancia_caminho_m") is not None:
            fv["distancia_m"] = resultado["distancia_caminho_m"]
            fv["distancia_confirmada"] = bool(resultado.get("distancia_caminho_confirmada"))
            fv["distancia_tipo"] = "confirmada" if fv["distancia_confirmada"] else "estimada"
        elif geo and fv.get("geo") and geo["preciso"] and fv["geo"]["preciso"] and \
                (geo["lat"], geo["lon"]) != (fv["geo"]["lat"], fv["geo"]["lon"]):
            fv["distancia_m"] = haversine_m(geo, fv["geo"])
            fv["distancia_confirmada"] = True
            fv["distancia_tipo"] = "confirmada"
        else:
            fv["distancia_m"] = None
            fv["distancia_confirmada"] = False
            fv["distancia_tipo"] = "nao_confirmada"
        fv["diferenca_numero"] = perto.get("diferenca_numero")
        fv["dentro_150m"] = bool(fv["distancia_confirmada"]
                                 and fv["distancia_m"] is not None
                                 and fv["distancia_m"] <= 150)
        resultado["fachada_via"] = fv

    # Google Maps: rota só quando caminho liberado (<=150m confirmado);
    # senão mapa do endereço da casa, sem trajeto longo.
    cand_final = resultado.get("fachada_indicada") or resultado.get("fachada_candidata")
    if (resultado["caminho_liberado"] and cand_final and numero
            and str(_num_int(cand_final)) != numero and rua_final):
        destino = ", ".join(x for x in [
            f"{rua_final} {_num_int(cand_final)}".strip(), bairro_final,
            f"{cidade}/{uf}".strip("/"), "Brasil"] if x)
        resultado["mapa_embed"] = (
            "https://maps.google.com/maps?saddr=" + quote(endereco_busca) +
            "&daddr=" + quote(destino) + "&z=18&output=embed")
        resultado["mapa_rota_url"] = (
            "https://www.google.com/maps/dir/?api=1&origin=" + quote(endereco_busca) +
            "&destination=" + quote(destino) + "&travelmode=walking")
        resultado["fachada_destino"] = destino
    else:
        resultado["mapa_rota_url"] = ""
        resultado["fachada_destino"] = ""

    # TRAVA DURA 150m (Diego): qualquer indicação/caminho fora da regra
    # é anulado aqui, não importa o caminho do código que o gerou.
    if not resultado["numero_na_lista"]:
        if not (resultado.get("distancia_confirmada")
                and resultado.get("distancia_m") is not None
                and resultado["distancia_m"] <= 150
                and resultado.get("pode_proximidade")):
            resultado["fachada_indicada"] = ""
            resultado["caminho_liberado"] = False
            resultado["rota_caminho"] = []
            resultado["mapa_rota_url"] = ""
        if resultado.get("distancia_confirmada") and \
                (resultado.get("distancia_m") or 0) > 150:
            resultado["motivo_bloqueio"] = (
                f"Distância real confirmada de {resultado['distancia_m']}m, "
                "acima de 150m: BLOQUEADO, não jogar venda.")

    resultado["prioridade_divulgacao"] = prioridade_divulgacao(resultado)
    deu = bool(resultado["numero_na_lista"])
    if request.args.get("origem") == "site":
        local = str(resultado.get("bairro_cidade", "") or "").strip()
        if not local:
            local = (bairro_final + " " + cidade_uf).strip()
        fonte = request.args.get("fonte", "")[:20]
        registrar("consulta_verde" if deu else "consulta_vermelha",
                  (cep[:5] + " " + local + (" [" + fonte + "]" if fonte else ""))[:100],
                  canal_de(fonte))
    return jsonify(resultado)


@app.route("/api/evento")
def api_evento():
    tipo = request.args.get("tipo", "")[:40]
    fonte = (request.args.get("fonte", "") or request.args.get("detalhe", ""))[:20]
    canal = canal_de(fonte)
    agora = int(time.time())
    novo = None
    existente = None
    if tipo in ("clique_whatsapp", "clique_lead"):
        novo = {"t": agora, "tipo": tipo,
                "nome": request.args.get("nome", "").strip()[:80],
                "telefone": request.args.get("telefone", "").strip()[:30],
                "plano": request.args.get("plano", "").strip()[:100],
                "cep": request.args.get("cep", "").strip()[:12],
                "cidade": request.args.get("cidade", "").strip()[:80],
                "endereco": request.args.get("endereco", "").strip()[:160],
                "fonte": fonte, "canal": canal}
        tel = re.sub(r"\D", "", novo["telefone"])
        if len(tel) >= 10:
            for lead in reversed(LEADS):
                if (re.sub(r"\D", "", lead.get("telefone", "")) == tel
                        and lead.get("cep") == novo["cep"]
                        and lead.get("canal", "cliente") == canal
                        and agora - lead["t"] < 3600):
                    existente = lead
                    break
        else:
            # Clique no WhatsApp sem telefone digitado ainda conta como
            # contato (o número aparece no WhatsApp do Diego), mas não
            # vira lead incompleto no painel.
            novo = None
    # A captura verde registra/atualiza o lead assim que o telefone fica
    # válido; atualização do mesmo lead não infla o contador.
    if tipo in ("visita", "clique_whatsapp", "clique_lead", "ficha_consulta",
                "cep_completo", "clicou_consultar", "erro_consulta"):
        ua = (request.headers.get("User-Agent") or "").lower()
        if tipo == "visita" and any(b in ua for b in ("bot", "crawl", "headless", "spider")):
            return jsonify(ok=True, ignorado="bot")
        if not (tipo == "clique_lead" and existente is not None):
            registrar(tipo, (request.args.get("detalhe", "") or fonte)[:80], canal)
    if novo is not None:
        if existente is None:
            if tipo == "clique_whatsapp" and not novo["plano"].startswith("VERDE"):
                novo["plano"] = "VERDE WhatsApp - " + novo["plano"]
            LEADS.append(novo)
            del LEADS[:-200]
        else:
            ja_clicou = existente.get("tipo") == "clique_whatsapp"
            for campo in ("nome", "telefone", "cep", "cidade", "endereco", "fonte"):
                if novo[campo]:
                    existente[campo] = novo[campo]
            if tipo == "clique_whatsapp":
                existente["tipo"] = tipo
                existente["plano"] = ("VERDE WhatsApp - " + novo["plano"]
                                      if novo["plano"] and not novo["plano"].startswith("VERDE")
                                      else novo["plano"] or existente.get("plano", ""))
            elif not ja_clicou and novo["plano"]:
                existente["plano"] = novo["plano"]
            existente["t"] = agora
    return jsonify(ok=True, lead_registrado=bool(novo))


@app.route("/api/stats")
def api_stats():
    canal = request.args.get("canal", "cliente").strip().lower()
    if canal not in ("cliente", "vendedor", "todos"):
        canal = "cliente"
    canais = ("cliente", "vendedor") if canal == "todos" else (canal,)

    def conta(tipo):
        return sum(STATS[(c, tipo)] for c in canais)

    leads = [l for l in LEADS if l.get("canal", "cliente") in canais]
    eventos = [e for e in EVENTOS if e.get("canal", "cliente") in canais]
    consultas = conta("consulta_verde") + conta("consulta_vermelha")
    contatos = conta("clique_whatsapp")
    visitas = conta("visita")
    return jsonify(
        canal=canal, visitas=visitas, consultas=consultas,
        verdes=conta("consulta_verde"), vermelhas=conta("consulta_vermelha"),
        contatos_whatsapp=contatos, leads_total=len(leads),
        verde_sem_clique=sum(1 for l in leads
                             if str(l.get("plano", "")).startswith("VERDE sem clique")),
        vermelho_lead=sum(1 for l in leads if str(l.get("plano", "")).startswith("VERMELHO")),
        taxa_consulta_pct=round(100 * consultas / visitas, 1) if visitas else 0,
        taxa_contato_pct=round(100 * contatos / consultas, 1) if consultas else 0,
        cep_completo=conta("cep_completo"), cliques_consultar=conta("clicou_consultar"),
        erros_consulta=conta("erro_consulta"),
        ultimos=eventos[-30:], leads=list(reversed(leads[-50:])),
    )


@app.route("/")
def index():
    return PAGINA


@app.route("/vendedor")
def vendedor():
    return PAGINA.replace(
        "const MODO_VENDEDOR = false;", "const MODO_VENDEDOR = true;").replace(
        "NIO Fibra — Consulte seu endereço | Infinity",
        "Infinity Vendedor — Consulte e venda NIO Fibra").replace(
        HERO_CLIENTE,
        "<div class=\"eyebrow\">Infinity • Parceiro oficial NIO Fibra</div>"
        "<h1>Infinity Vendedor</h1><p class=\"subtitulo\">NIO Fibra — consulte e venda. Comissão: 600 R$240 | "
        "800 R$300 | 1G R$310 | mesh R$320. Instalou, recebeu na hora! CDOI só o próprio "
        "condomínio; CDOE só fachada livre com distância confirmada até 150m.</p>")


HERO_CLIENTE = """<div class="eyebrow">Infinity • Parceiro oficial NIO Fibra</div>
<h1>Internet fibra com instalação grátis</h1>
<p class="subtitulo">Veja se a <strong>NIO Fibra</strong> atende sua casa. Consulta rápida, sem compromisso e sem cobrança.</p>
<div class="beneficios" aria-label="Benefícios">
<span>✓ Instalação grátis</span><span>✓ Modem Wi-Fi incluso</span><span>✓ 1º pagamento em 30 dias</span>
</div>"""

PAGINA = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NIO Fibra — Consulte seu endereço | Infinity</title>
<meta name="description" content="Consulte a viabilidade da NIO Fibra no seu endereço. Instalação grátis, modem Wi-Fi incluso e primeiro pagamento em 30 dias.">
<!-- Meta Pixel 692064803705641: sem dados pessoais nos eventos (sem nome/telefone/CEP/CPF/e-mail) -->
<script>
!function(f,b,e,v,n,t,s){if(f.fbq)return;n=f.fbq=function(){n.callMethod?
n.callMethod.apply(n,arguments):n.queue.push(arguments)};if(!f._fbq)f._fbq=n;
n.push=n;n.loaded=!0;n.version='2.0';n.queue=[];t=b.createElement(e);t.async=!0;
t.src=v;s=b.getElementsByTagName(e)[0];s.parentNode.insertBefore(t,s)}(window,
document,'script','https://connect.facebook.net/en_US/fbevents.js');
fbq('set', 'autoConfig', false, '692064803705641');
fbq('init', '692064803705641');
fbq('track', 'PageView');
</script>
<noscript><img height="1" width="1" style="display:none" alt=""
src="https://www.facebook.com/tr?id=692064803705641&ev=PageView&noscript=1"></noscript>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
body{font-family:system-ui,sans-serif;background:#061a33;color:#fff;margin:0;padding:14px}
.card{max-width:520px;margin:auto;background:#0b2a52;border-radius:18px;padding:22px}
.eyebrow{color:#ffb020;font-weight:900;letter-spacing:.02em;text-transform:uppercase;font-size:.82rem}
h1{margin:8px 0 8px;font-size:2rem;line-height:1.08}
.subtitulo{font-size:1.08rem;line-height:1.45;margin:0 0 14px}
.beneficios{display:flex;flex-wrap:wrap;gap:7px;margin:0 0 18px}
.beneficios span{background:#123a6e;border:1px solid #3d6ea5;border-radius:999px;padding:7px 10px;font-weight:800;font-size:.92rem}
.consulta{background:#071f3d;border:2px solid #ff7a00;border-radius:16px;padding:16px;margin-top:4px}
.consulta h2{margin:0 0 4px;font-size:1.3rem}.consulta .ajuda{margin:0 0 6px;opacity:.92}
#cep{font-size:1.35rem;font-weight:800;letter-spacing:.04em;padding:16px}
#numero{font-size:1.15rem;padding:14px}
.confianca{text-align:center;margin:10px 0 0;font-size:.94rem;opacity:.94}
details.complemento{margin-top:14px}details.complemento summary{cursor:pointer;font-weight:700}
label{display:block;margin:14px 0 4px;font-weight:700}
input,select{width:100%;padding:12px;border-radius:10px;border:0;font-size:1rem;box-sizing:border-box}
button{width:100%;padding:16px;margin-top:18px;border:0;border-radius:12px;font-size:1.1rem;font-weight:800;background:#ff7a00;color:#fff;cursor:pointer}
#resultado{margin-top:16px;padding:14px;border-radius:12px;display:none}
.ok{background:#0a5c2e}.nao{background:#7a1f1f}
.plano{background:#123a6e;border-radius:12px;padding:12px;margin:8px 0}
iframe.mapa{width:100%;height:260px;border:0;border-radius:12px;margin-top:10px;background:#123a6e}
a.btn{display:block;text-align:center;background:#25d366;color:#fff;padding:14px;border-radius:12px;font-weight:800;text-decoration:none;margin:10px 0}
#cdoeBox{margin-top:16px;padding:14px;border-radius:12px;background:#123a6e;display:none}
.chip{display:inline-block;background:#0b2a52;border:2px solid #3d6ea5;border-radius:999px;padding:4px 10px;margin:3px;font-weight:700}
.chip.perto{border-color:#ffb020}.chip.exato{background:#0a5c2e;border-color:#25d366}
.cdoe{border-top:1px solid #3d6ea5;padding:8px 0}.cdoe:first-of-type{border-top:0}
#mapaCaminho{height:340px;border-radius:12px;margin-top:10px;z-index:0}
.ponto{border-radius:50%;border:2px solid #fff;color:#fff;font-weight:800;text-align:center;line-height:26px;font-size:11px;box-shadow:0 1px 4px rgba(0,0,0,.5)}
.ponto.atendido{background:#d32f2f}.ponto.cliente{background:#1565c0;width:34px!important;height:34px!important;line-height:32px}
.ponto.cdoe{background:#ff7a00;width:34px!important;height:34px!important;line-height:32px}
.ponto-trajeto{width:10px;height:10px;border-radius:50%;background:#d32f2f;border:2px solid #fff;box-shadow:0 1px 3px rgba(0,0,0,.5)}
.destaque{margin-top:16px;padding:16px;border-radius:14px;background:#0a5c2e;border:3px solid #25d366}
.destaque.semvia{background:#123a6e;border-color:#ffb020}
.planoB{margin-top:16px;padding:16px;border-radius:14px;background:#3a2a06;border:3px solid #ffb020}
.numerao{font-size:2rem;font-weight:900;line-height:1.1}
iframe.mapa.grande{height:330px}
.captura{margin-top:16px;padding:18px;border-radius:16px;background:#0a5c2e;border:3px solid #25d366;scroll-margin-top:12px}
.captura h2{margin:0 0 4px;font-size:1.45rem}.captura p{margin:4px 0 10px}
.captura input{font-size:1.08rem;padding:15px}
.planos{display:grid;grid-template-columns:1fr;gap:8px;margin-top:6px}
.plano-opcao{display:flex;align-items:center;gap:10px;background:#123a6e;border:2px solid #3d6ea5;border-radius:12px;padding:13px;margin:0;cursor:pointer;font-weight:700}
.plano-opcao input{width:auto;margin:0;accent-color:#25d366;transform:scale(1.25)}
.plano-opcao:has(input:checked){background:#0b2a52;border-color:#25d366;box-shadow:0 0 0 2px #25d366 inset}
.plano-opcao small{display:block;font-weight:600;opacity:.9}
.btn-whats{padding:20px 14px;font-size:1.28rem;background:#25d366;color:#fff;box-shadow:0 6px 18px rgba(0,0,0,.35)}
.btn-chamar{background:#fff;color:#0a5c2e;padding:15px}
.status-lead{min-height:1.35em;margin:10px 0 0;font-weight:800}
.captura details{margin-top:14px}.captura summary{cursor:pointer;font-weight:700}
#ctaVerde{display:none;position:fixed;left:12px;right:12px;bottom:calc(12px + env(safe-area-inset-bottom));z-index:50;max-width:520px;margin:auto;padding:18px 14px;border-radius:16px;background:#25d366;color:#fff;font-size:1.18rem;box-shadow:0 8px 28px rgba(0,0,0,.5)}
body.com-cta{padding-bottom:104px}
@media(min-width:560px){.planos{grid-template-columns:1fr 1fr 1fr}.plano-opcao{align-items:flex-start}}
</style></head><body><div class="card">
""" + HERO_CLIENTE + """
<div class="consulta">
<h2>Consulte seu endereço</h2>
<p class="ajuda">Comece pelo CEP. É só isso pra saber se tem fibra na sua rua.</p>
<label for="cep">1. Seu CEP</label><input id="cep" inputmode="numeric" autocomplete="postal-code" enterkeyhint="next" placeholder="00000-000">
<div id="numeroBox" style="display:none">
<label for="numero">2. Número da casa</label><input id="numero" inputmode="numeric" enterkeyhint="done" placeholder="123 (ou quadra/lote/bloco)">
</div>
<div id="endereco" aria-live="polite"></div>
<div id="ruaBox" style="display:none">
<label>Sua rua</label><input id="rua" list="ruasViaveis" placeholder="Escolha sua rua na lista abaixo">
<datalist id="ruasViaveis"></datalist>
</div>
<div id="ruasBox" style="display:none">
<label>Ruas com viabilidade nessa cidade (escolha a sua)</label>
<select id="ruaSelect" onchange="escolherRua()"><option value="">Buscando ruas no DFV…</option></select>
<div id="ruasStatus"></div>
</div>
<details class="complemento"><summary>Complemento (opcional)</summary>
<label for="complemento">Casa, apartamento, bloco ou fundos</label><input id="complemento" placeholder="Só se tiver">
</details>
<button id="btnConsultar" onclick="consultar()">Consultar meu endereço</button>
<p class="confianca">🔒 Parceiro oficial Infinity • Sem compromisso • A consulta não gera cobrança</p>
</div>
<h2>Planos NIO Fibra</h2>
<div class="plano">600 mega — R$ 110/mês</div>
<div class="plano"><strong>800 mega — R$ 140/mês + chip de 15 GB GRÁTIS</strong></div>
<div class="plano">1 giga — R$ 170/mês + chip GRÁTIS</div>
<p>Instalação grátis, modem Wi-Fi incluso e primeiro pagamento só em 30 dias. Instalou, já pode pedir seu chip grátis!</p>
<p id="ofertaSP" style="display:none"><strong>São Paulo: 800 mega R$ 70, 1 giga R$ 85, 1 giga com rede mesh R$ 130!</strong></p>
<div id="resultado"></div>
<div id="fechar" class="captura" style="display:none">
<h2>✅ Tem viabilidade na sua casa!</h2>
<p>Escolha o plano e toque no botão verde. Instalação grátis e 1º pagamento só em 30 dias.</p>
<label>Seu nome</label>
<input id="nome" autocomplete="given-name" enterkeyhint="next" placeholder="Seu nome">
<label>Seu WhatsApp</label>
<input id="telefone" type="tel" inputmode="tel" autocomplete="tel" enterkeyhint="done" placeholder="(21) 99999-9999">
<label>Plano que você quer</label>
<div class="planos" id="planosNacionais">
<label class="plano-opcao"><input type="radio" name="plano" value="600 mega — R$ 110/mês"><span>600 mega<small>R$ 110/mês</small></span></label>
<label class="plano-opcao"><input type="radio" name="plano" value="800 mega — R$ 140/mês + chip de 15 GB GRÁTIS" checked><span>800 mega ⭐<small>R$ 140/mês + chip 15 GB grátis</small></span></label>
<label class="plano-opcao"><input type="radio" name="plano" value="1 giga — R$ 170/mês + chip GRÁTIS"><span>1 giga<small>R$ 170/mês + chip grátis</small></span></label>
</div>
<div class="planos" id="planosSP" style="display:none">
<label class="plano-opcao"><input type="radio" name="plano" value="São Paulo: 800 mega — R$ 70/mês + chip GRÁTIS"><span>800 mega ⭐<small>R$ 70/mês + chip grátis</small></span></label>
<label class="plano-opcao"><input type="radio" name="plano" value="São Paulo: 1 giga — R$ 85/mês + chip GRÁTIS"><span>1 giga<small>R$ 85/mês + chip grátis</small></span></label>
<label class="plano-opcao"><input type="radio" name="plano" value="São Paulo: 1 giga com rede mesh — R$ 130/mês + chip GRÁTIS"><span>1 giga mesh<small>R$ 130/mês + chip grátis</small></span></label>
</div>
<button type="button" class="btn-whats" onclick="enviar()">💬 Fechar pelo WhatsApp</button>
<button type="button" class="btn-chamar" onclick="pedirLigacao()">Prefiro que me chamem</button>
<p class="status-lead" id="statusLead" aria-live="polite"></p>
<details>
<summary>CPF e e-mail (opcional, pode deixar pra depois)</summary>
<label>CPF</label><input id="cpf" inputmode="numeric" autocomplete="off" placeholder="000.000.000-00">
<label>E-mail</label><input id="email" type="email" autocomplete="email" placeholder="voce@email.com">
</details>
</div>
<div id="mapaBox"></div>
<div id="cdoeBox"></div>
<div id="lead" style="display:none">
<label>Seu nome</label><input id="nomeLead" autocomplete="given-name" placeholder="Nome">
<label>Seu WhatsApp (avisamos quando chegar)</label><input id="telefoneLead" type="tel" inputmode="tel" autocomplete="tel" placeholder="(21) 99999-9999">
<button onclick="enviarLead()">Me avisa quando chegar</button>
</div>
</div>
<button type="button" id="ctaVerde" onclick="acaoCtaVerde()">💬 Tem viabilidade — fechar no WhatsApp</button>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
let dadosEndereco = {};
const MODO_VENDEDOR = false;
let fachadaIndicada = ''; let cdoesRota = []; let ultimoResultado = {};
const FONTE = new URLSearchParams(location.search).get('fonte') || new URLSearchParams(location.search).get('utm_source') || (location.pathname.startsWith('/vendedor') ? 'vendedor' : '');
function evento(tipo, detalhe){ fetch('/api/evento?tipo=' + tipo + '&fonte=' + encodeURIComponent(FONTE) + '&detalhe=' + encodeURIComponent(detalhe || FONTE)); }
// Meta Pixel: só nome do evento + categoria do canal. NUNCA nome/telefone/CEP/CPF/e-mail/endereço.
function pixelEvento(nome, conteudo){
  try { if (window.fbq) fbq('track', nome, {
    content_name: conteudo,
    content_category: MODO_VENDEDOR ? 'vendedor' : 'cliente'
  }); } catch (_) {}
}
try { if (!sessionStorage.getItem('nio_visita')) { sessionStorage.setItem('nio_visita','1'); evento('visita'); } } catch (_) { evento('visita'); }
const $ = id => document.getElementById(id);
const esc = s => String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let cepCompletoRegistrado = '';
if (MODO_VENDEDOR) $('numeroBox').style.display = 'block';
$('cep').addEventListener('input', async e => {
  const cep = e.target.value.replace(/\\D/g,'').slice(0,8);
  e.target.value = cep.length > 5 ? cep.slice(0,5) + '-' + cep.slice(5) : cep;
  if (!MODO_VENDEDOR) $('numeroBox').style.display = cep.length === 8 ? 'block' : 'none';
  if (cep.length !== 8) { $('ofertaSP').style.display = 'none'; return; }
  if (cepCompletoRegistrado !== cep) { cepCompletoRegistrado = cep; evento('cep_completo', cep.slice(0,5)); }
  try {
    const r = await fetch('https://viacep.com.br/ws/' + cep + '/json/');
    const d = await r.json();
    if (!d.erro) {
      dadosEndereco = d;
      $('ofertaSP').style.display = d.uf === 'SP' ? 'block' : 'none';
      if (d.logradouro) { $('rua').value = d.logradouro; $('ruaBox').style.display = 'none'; $('ruasBox').style.display = 'none'; }
      else { $('ruaBox').style.display = 'block'; carregarRuas(cep); }
      $('endereco').innerHTML = '<p>📍 <strong>' + esc(d.logradouro || 'Escolha sua rua na lista abaixo') + '</strong> — ' +
        esc(d.bairro) + ', ' + esc(d.localidade) + '/' + esc(d.uf) + '</p>';
      $('numero').focus();
    } else {
      $('endereco').innerHTML = '<p>⚠️ Não achei esse CEP. Confere os números e tenta de novo — isso não quer dizer que não tem fibra.</p>';
      evento('erro_consulta', 'cep_nao_encontrado');
    }
  } catch (_) {
    $('endereco').innerHTML = '<p>⚠️ Falha de conexão ao buscar o CEP. Tenta de novo em instantes.</p>';
    evento('erro_consulta', 'viacep_falha');
  }
});

let ruasTimer = null;
function escolherRua(){ if ($('ruaSelect').value) $('rua').value = $('ruaSelect').value; }
async function carregarRuas(cep){
  $('ruasBox').style.display = 'block';
  clearTimeout(ruasTimer);
  try {
    const r = await fetch('/api/ruas?cep=' + cep);
    const d = await r.json();
    if (!d.ok || !d.cep_unico) { $('ruasBox').style.display = 'none'; return; }
    const atual = $('ruaSelect').value;
    $('ruaSelect').innerHTML = '<option value="">' +
      (d.ruas.length ? 'Escolha sua rua (' + d.ruas.length + ' com viabilidade)' : 'Buscando ruas no DFV…') + '</option>' +
      d.ruas.map(x => '<option value="' + esc(x.rua) + '">' + esc(x.rua) +
        (x.bairro ? ' — ' + esc(x.bairro) : '') + '</option>').join('');
    if (atual) $('ruaSelect').value = atual;
    $('ruasViaveis').innerHTML = d.ruas.map(x => '<option value="' + esc(x.rua) + '">').join('');
    $('ruasStatus').innerHTML = '<p>' + (d.completo
      ? 'Lista completa do DFV: ' + d.ruas.length + ' ruas com viabilidade em ' + esc(d.cidade) + '/' + esc(d.uf) + '. Se a sua não está na lista, ela não consta com fachada.'
      : 'Buscando ruas com viabilidade no DFV… ' + d.ruas.length + ' encontradas (' +
        d.processados + '/' + d.total_codigos + ' rotas). Pode escolher assim que a sua aparecer.') + '</p>';
    if (!d.completo) ruasTimer = setTimeout(() => carregarRuas(cep), 1000);
  } catch (_) { ruasTimer = setTimeout(() => carregarRuas(cep), 2000); }
}
function ruaAtual(){ return $('rua').value.trim() || dadosEndereco.logradouro || ''; }
let mapaLeaflet = null;
function blocoFachada(titulo, f, classe){
  if (!f || !f.numero) return '';
  let h = '<div class="' + classe + '"><p style="margin-top:0"><strong>' + titulo + '</strong></p>' +
    '<div class="numerao">nº ' + esc(f.numero) + '</div>' +
    '<p>' + esc(f.endereco || '') + (f.codigo ? '<br>CDOE: <strong>' + esc(f.codigo) + '</strong>' : '') + '</p>';
  if (f.mapa_embed) h += '<p><strong>Mapa da fachada</strong></p><iframe class="mapa grande" loading="lazy" src="' + esc(f.mapa_embed) + '"></iframe>';
  if (f.streetview_embed) h += '<p><strong>Foto da fachada (Street View — confira o número)</strong></p><iframe class="mapa grande" loading="lazy" src="' + esc(f.streetview_embed) + '"></iframe>';
  h += '<a class="btn" target="_blank" href="' + esc(f.streetview_url || f.mapa_url) + '">Abrir fachada no Google Maps</a></div>';
  return h;
}
function mostrarMapa(d){
  let h = '';
  const fc = d.fachada_cliente || {};
  const fv = d.fachada_via || {};
  // 1) Fachada do cliente SEMPRE em destaque (com via ou sem via)
  h += blocoFachada(d.numero_na_lista
      ? '✅ FACHADA DO CLIENTE — TEM VIABILIDADE NESSE NÚMERO'
      : '📍 FACHADA DO CLIENTE — SEM VIABILIDADE NESSE NÚMERO',
    fc, 'destaque' + (d.numero_na_lista ? '' : ' semvia'));
  // 2) Sem via: plano B pro vendedor — fachada viável mais perto + CDOE + cálculo
  if (MODO_VENDEDOR && !d.numero_na_lista && fv.numero) {
    let dist = '';
    if (fv.distancia_m != null && fv.distancia_confirmada) {
      dist = '<p style="font-size:1.15rem">' + (fv.dentro_150m
          ? '✅ <strong>PODE JOGAR</strong> — ' + esc(fv.distancia_m) + 'm reais da casa (até 150m).'
          : '❌ <strong>BLOQUEADO</strong> — ' + esc(fv.distancia_m) + 'm reais da casa, acima de 150m. Não jogar venda.') + '</p>';
    } else {
      dist = '<p style="font-size:1.15rem">⚠️ <strong>NÃO LIBERADO</strong> — distância real ainda não confirmada pelo geolocalizador' +
        (fv.diferenca_numero != null ? ' (' + esc(fv.diferenca_numero) + ' números de diferença)' : '') +
        '. Confira no mapa/foto; só libera com distância real confirmada até 150m.</p>';
    }
    h += '<div class="planoB"><p style="margin-top:0"><strong>🟠 PLANO B — FACHADA VIÁVEL MAIS PERTO DO CLIENTE</strong></p>' +
      '<div class="numerao">nº ' + esc(fv.numero) + '</div>' +
      '<p>CDOE que atende: <strong>' + esc(fv.codigo || '') + '</strong> · fachada com viabilidade: <strong>nº ' + esc(fv.numero) + '</strong><br>' +
      esc(fv.endereco || '') + '</p>' + dist +
      (fv.mapa_embed ? '<p><strong>Mapa da fachada com via</strong></p><iframe class="mapa grande" loading="lazy" src="' + esc(fv.mapa_embed) + '"></iframe>' : '') +
      (fv.streetview_embed ? '<p><strong>Foto da fachada com via (Street View — confira o número)</strong></p><iframe class="mapa grande" loading="lazy" src="' + esc(fv.streetview_embed) + '"></iframe>' : '') +
      '<a class="btn" target="_blank" href="' + esc(fv.streetview_url || fv.mapa_url) + '">Abrir fachada com via no Google Maps</a></div>';
  }
  // 3) Rota pontinhos SÓ com distância real confirmada <=150m
  const pontos = d.pontos_mapa || [];
  if (MODO_VENDEDOR && d.caminho_liberado && pontos.length > 1) {
    h += '<p><strong>Caminho da CDOE até a casa do cliente — ' + esc(d.distancia_caminho_m) + 'm ✅ dentro dos 150m</strong>' +
      '<br><small>🔴 pontinhos vermelhos = caminho da CDOE até a casa · 🟠 laranja = CDOE/fachada com via · 🔵 azul = casa do cliente</small></p><div id="mapaCaminho"></div>';
    if (d.mapa_rota_url) h += '<a class="btn" target="_blank" href="' + esc(d.mapa_rota_url) + '">Ver distância no Google Maps</a>';
  }
  $('mapaBox').innerHTML = h;
  if (MODO_VENDEDOR && d.caminho_liberado && pontos.length > 1 && window.L && $('mapaCaminho')) {
    if (mapaLeaflet) { mapaLeaflet.remove(); mapaLeaflet = null; }
    mapaLeaflet = L.map('mapaCaminho');
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      {attribution: '© OpenStreetMap'}).addTo(mapaLeaflet);
    const latlngs = [];
    pontos.forEach(p => {
      const icone = L.divIcon({className: '', iconSize: [36, 36],
        html: '<div class="ponto ' + p.tipo + '" style="width:36px;height:36px">' + esc(p.numero) + '</div>'});
      const rotulo = p.tipo === 'cliente' ? 'Casa do cliente: nº ' + p.numero
        : 'CDOE' + (p.codigo ? ' ' + p.codigo : '') + ' — fachada com via nº ' + p.numero;
      L.marker([p.lat, p.lon], {icon: icone}).addTo(mapaLeaflet).bindPopup(rotulo);
      latlngs.push([p.lat, p.lon]);
    });
    if ((d.rota_caminho || []).length > 1) {
      const rota = d.rota_caminho;
      L.polyline(rota, {color: '#d32f2f', weight: 3, opacity: .55}).addTo(mapaLeaflet);
      const dot = L.divIcon({className: '', iconSize: [10, 10], html: '<div class="ponto-trajeto"></div>'});
      let acc = 0;
      for (let i = 1; i < rota.length; i++) {
        const a = L.latLng(rota[i-1]), b = L.latLng(rota[i]);
        const seg = a.distanceTo(b); let t = 15 - acc;
        while (t < seg) {
          const f = t / seg;
          L.marker([a.lat + (b.lat-a.lat)*f, a.lng + (b.lng-a.lng)*f],
            {icon: dot, interactive: false}).addTo(mapaLeaflet);
          t += 15;
        }
        acc = (acc + seg) % 15;
      }
      rota.forEach(c => latlngs.push(c));
    }
    mapaLeaflet.fitBounds(latlngs, {padding: [30, 30], maxZoom: 19});
  }
}
function mostrarCdoe(d, numero){
  const box = $('cdoeBox');
  const rotas = d.cdoes_rua || [];
  const nums = d.numeros_via || [];
  if (!rotas.length && !nums.length) { box.style.display = 'none'; box.innerHTML = ''; return; }
  const alvo = parseInt(numero || '0', 10);
  const perto = d.cdoe_mais_proxima || {};
  let h = '';
  if (d.tem_cdoe_rua) h += '<p style="margin-top:0"><strong>✅ Tem CDOE na sua rua</strong> — ' + rotas.length + ' CDOE(s) atendem essa rua.</p>';
  else if (rotas.length) h += '<p style="margin-top:0"><strong>CDOI/condomínio nessa rua</strong> — só abre se atender o próprio condomínio.</p>';
  if (perto.codigo) {
    h += '<p>📍 <strong>' + (perto.atende_numero ? 'CDOE que atende o seu número' : (d.numero_na_lista ? 'CDOE da sua rua (seu número confirmado no DFV)' : 'CDOE mais próxima da sua casa')) +
      ': ' + esc(perto.codigo) + '</strong>';
    if (perto.numero_mais_proximo) h += '<br>Fachada mais perto de você: <strong>nº ' + esc(perto.numero_mais_proximo) + '</strong>';
    if (perto.distancia_m != null && perto.distancia_confirmada) h += ' — ' + esc(perto.distancia_m) + 'm reais confirmados' +
      (perto.distancia_m <= 150 ? ' ✅ dentro dos 150m' : ' ❌ acima de 150m, bloqueado');
    else if (perto.diferenca_numero != null && !perto.atende_numero) h += ' — ' + esc(perto.diferenca_numero) + ' números de diferença do seu';
    h += '</p>';
  }
  if (nums.length) {
    const ordenados = nums.slice().sort((a,b) =>
      Math.abs((parseInt(a,10)||0)-alvo) - Math.abs((parseInt(b,10)||0)-alvo));
    h += '<p><strong>Numerações com viabilidade nessa rua</strong> (mais perto do seu número primeiro):</p><p>' +
      ordenados.slice(0, 40).map(n => {
        const v = parseInt(n, 10) || 0;
        const cls = String(v) === String(numero) ? 'chip exato' : 'chip';
        return '<span class="' + cls + '">' + esc(n) + '</span>';
      }).join('') +
      (ordenados.length > 40 ? '<br>…e mais ' + (ordenados.length - 40) + ' números com via nessa rua.' : '') +
      '<br><small>Verde = seu número. Número perto no papel não é metro: só joga com distância real confirmada até 150m no plano B acima.</small></p>';
  }
  if (rotas.length > 1) {
    h += rotas.slice(0, 5).map(c => '<div class="cdoe"><strong>' + esc(c.codigo) + '</strong>' +
      (c.numero_mais_proximo ? ' — fachada mais perto: nº ' + esc(c.numero_mais_proximo) : '') +
      (c.distancia_m != null && c.distancia_confirmada ? ' · ' + esc(c.distancia_m) + 'm reais' + (c.distancia_m <= 150 ? ' ✅' : ' ❌ bloqueado') : '') +
      (c.total_numeros ? ' · ' + esc(c.total_numeros) + ' número(s) com via' : '') + '</div>').join('');
  }
  box.innerHTML = h;
  box.style.display = 'block';
}
async function consultar() {
  const cep = $('cep').value.replace(/\\D/g,'');
  const numero = ($('numero').value.match(/\\d+/)||[''])[0];
  const box = $('resultado');
  evento('clicou_consultar', cep.slice(0,5));
  box.style.display = 'block';
  if (cep.length !== 8) {
    box.className = 'nao';
    box.innerHTML = '<strong>Confere o CEP:</strong> faltam dígitos (são 8 números). Isso não é falta de viabilidade — completa o CEP e consulta de novo.';
    evento('erro_consulta', 'cep_incompleto'); $('cep').focus(); return;
  }
  if (!numero) {
    box.className = 'nao';
    box.innerHTML = '<strong>Falta o número da casa.</strong> Sem número não dá pra confirmar a fachada — coloca o número e consulta de novo.';
    evento('erro_consulta', 'sem_numero'); $('numero').focus(); return;
  }
  pixelEvento('Search', 'consulta_cep');
  const btn = $('btnConsultar'); btn.disabled = true; btn.textContent = 'Consultando…';
  box.className = ''; box.textContent = 'Consultando DFV + mapa da sua fachada…';
  $('mapaBox').innerHTML = ''; $('cdoeBox').style.display = 'none';
  $('fechar').style.display = 'none'; $('lead').style.display = 'none'; esconderCtaVerde();
  const qs = '/api/viabilidade?origem=site&cep=' + cep + '&numero=' + numero +
    '&rua=' + encodeURIComponent(ruaAtual()) +
    '&cidade=' + encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||'')) +
    '&bairro=' + encodeURIComponent(dadosEndereco.bairro||'') +
    '&fonte=' + encodeURIComponent(FONTE);
  let d;
  try {
    const r = await fetch(qs);
    d = await r.json();
  } catch (_) {
    btn.disabled = false; btn.textContent = 'Consultar meu endereço';
    box.className = 'nao';
    box.innerHTML = '<strong>Falha de conexão na consulta.</strong> Tenta de novo em instantes — isso não quer dizer que não tem fibra no seu endereço.';
    evento('erro_consulta', 'rede'); return;
  }
  btn.disabled = false; btn.textContent = 'Consultar meu endereço';
  if (!d.ok) {
    box.className = 'nao';
    box.innerHTML = '<strong>' + esc(d.erro || 'Não consegui consultar agora. Tenta de novo.') + '</strong>';
    evento('erro_consulta', 'servidor'); return;
  }
  ultimoResultado = d;
  mostrarCdoe(d, numero);
  mostrarMapa(d);
  const deuVia = d.ok && d.numero_na_lista;
  fachadaIndicada = d.fachada_indicada || ''; cdoesRota = d.cdoes || [];
  if (deuVia) {
    box.className = 'ok';
    box.innerHTML = '<strong>✓ Tem viabilidade no seu endereço!</strong><br>' + esc(d.endereco) +
      '<br>Número da fachada confirmado: <strong>' + esc(numero) + '</strong>' +
      ($('complemento').value ? '<br>Complemento confirmado na via: <strong>' + esc($('complemento').value) + '</strong>' : '') +
      '<br>Escolha o plano aqui embaixo e toque no botão verde do WhatsApp. O mapa e a foto da sua fachada estão logo abaixo da captura.';
    mostrarCapturaVerde(d);
  } else if (MODO_VENDEDOR && d.ok && d.fachada_indicada && d.distancia_confirmada) {
    box.className = 'ok';
    box.innerHTML = '<strong>Número fora da fachada, mas tem fachada livre confirmada até 150m.</strong><br>' +
      'Fachada indicada pra jogar: <strong>' + esc(d.fachada_indicada) + '</strong> — distância confirmada: <strong>' + esc(d.distancia_m) + 'm</strong><br>' +
      'CDO(s): ' + esc(cdoesRota.join(', ')) + '<br>Capture nome/WhatsApp/plano aqui embaixo; mapa e foto da fachada logo abaixo.';
    mostrarCapturaVerde(d);
  } else {
    box.className = 'nao';
    let extra = '';
    if (MODO_VENDEDOR && d.fachada_candidata) extra = '<br>Fachada candidata: <strong>' + esc(d.fachada_candidata) + '</strong> (não liberada automaticamente).';
    if (MODO_VENDEDOR && d.motivo_bloqueio) extra += '<br>' + esc(d.motivo_bloqueio);
    if (MODO_VENDEDOR && cdoesRota.length) extra += '<br>CDO(s): ' + esc(cdoesRota.join(', '));
    box.innerHTML = (d.cep_unico
      ? '<strong>CEP único: escolha sua rua na lista de ruas com viabilidade acima</strong> e consulte de novo com o número. Sem confirmar rua/número no DFV, não abre venda.'
      : '<strong>Sem viabilidade confirmada no seu número.</strong><br>Confira sua casa no mapa/foto da fachada abaixo, confirme rua/número/quadra/lote/complemento e deixe seu telefone que a gente confere e te avisa.')
      + extra;
    $('fechar').style.display = 'none'; $('lead').style.display = 'block'; esconderCtaVerde();
  }
}
function enderecoMsg(){
  return (ruaAtual() || '') + ', ' + $('numero').value + ' ' + $('complemento').value +
    ' - ' + (dadosEndereco.bairro || '') + ', ' +
    (dadosEndereco.localidade || '') + '/' + (dadosEndereco.uf || '');
}
const WHATSAPP_NUMERO = '""" + WHATSAPP + """';
let verdeAtivo = false;
let leadVerdeAssinatura = '';
let leadPixelAssinatura = '';
let leadVerdeTimer = null;
let observadorFechar = null;
function cidadeAtual(){
  if (dadosEndereco.localidade) return dadosEndereco.localidade + '/' + (dadosEndereco.uf || '');
  const bc = String(ultimoResultado.bairro_cidade || '');
  return (bc.includes('|') ? bc.split('|').pop() : bc).trim();
}
function ufAtual(){ return (cidadeAtual().split('/')[1] || dadosEndereco.uf || '').trim().toUpperCase(); }
function planoAtual(){
  const marcado = document.querySelector('input[name="plano"]:checked');
  return marcado ? marcado.value : '800 mega — R$ 140/mês + chip de 15 GB GRÁTIS';
}
function telefoneDigitos(id){ return $(id).value.replace(/\\D/g,'').slice(0,11); }
function telefoneValido(id){
  const tel = telefoneDigitos(id);
  return (tel.length === 10 || tel.length === 11) && parseInt(tel.slice(0,2),10) >= 11;
}
function formatarTelefone(campo){
  const tel = campo.value.replace(/\\D/g,'').slice(0,11);
  if (tel.length <= 2) campo.value = tel;
  else if (tel.length <= 6) campo.value = '(' + tel.slice(0,2) + ') ' + tel.slice(2);
  else if (tel.length <= 10) campo.value = '(' + tel.slice(0,2) + ') ' + tel.slice(2,6) + '-' + tel.slice(6);
  else campo.value = '(' + tel.slice(0,2) + ') ' + tel.slice(2,7) + '-' + tel.slice(7);
}
function esconderCtaVerde(){
  verdeAtivo = false;
  $('ctaVerde').style.display = 'none';
  document.body.classList.remove('com-cta');
}
function mostrarCapturaVerde(d){
  const sp = ufAtual() === 'SP';
  $('planosSP').style.display = sp ? 'grid' : 'none';
  $('planosNacionais').style.display = sp ? 'none' : 'grid';
  const atual = planoAtual();
  if (sp && !atual.startsWith('São Paulo:')) document.querySelector('#planosSP input').checked = true;
  if (!sp && atual.startsWith('São Paulo:')) document.querySelectorAll('#planosNacionais input')[1].checked = true;
  $('fechar').style.display = 'block';
  $('lead').style.display = 'none';
  verdeAtivo = true;
  if (!telefoneValido('telefone')) $('statusLead').textContent = '';
  if ('IntersectionObserver' in window) {
    if (observadorFechar) observadorFechar.disconnect();
    observadorFechar = new IntersectionObserver(entradas => {
      const visivel = entradas.some(e => e.isIntersecting);
      $('ctaVerde').style.display = (verdeAtivo && !visivel) ? 'block' : 'none';
      document.body.classList.toggle('com-cta', verdeAtivo && !visivel);
    }, {threshold: 0.12});
    observadorFechar.observe($('fechar'));
  }
  requestAnimationFrame(() => $('fechar').scrollIntoView({behavior:'smooth', block:'start'}));
  if (telefoneValido('telefone')) registrarLeadVerde(false);
}
function acaoCtaVerde(){
  if (telefoneValido('telefone')) { enviar(); return; }
  $('fechar').scrollIntoView({behavior:'smooth', block:'start'});
  setTimeout(() => ($('nome').value.trim() ? $('telefone') : $('nome')).focus(), 450);
}
function parametrosLead(tipo, plano){
  return new URLSearchParams({
    tipo: tipo, nome: $('nome').value.trim(), telefone: $('telefone').value,
    plano: plano, cep: $('cep').value, cidade: cidadeAtual(),
    endereco: enderecoMsg(), fonte: FONTE
  }).toString();
}
async function registrarLeadVerde(avisar) {
  if (!telefoneValido('telefone')) {
    if (avisar) {
      $('statusLead').textContent = 'Coloca seu WhatsApp com DDD pra gente te chamar.';
      $('telefone').focus();
    }
    return false;
  }
  const assinatura = [$('nome').value.trim(), telefoneDigitos('telefone'), planoAtual(), $('cep').value].join('|');
  if (assinatura === leadVerdeAssinatura) {
    if (avisar) $('statusLead').textContent = '✓ Pronto! A gente te chama no WhatsApp pra fechar.';
    return true;
  }
  leadVerdeAssinatura = assinatura;
  try {
    await fetch('/api/evento?' + parametrosLead('clique_lead', 'VERDE sem clique - ' + planoAtual()),
      {keepalive: true});
    const assinaturaPixel = telefoneDigitos('telefone') + '|' + $('cep').value;
    if (verdeAtivo && leadPixelAssinatura !== assinaturaPixel) {
      leadPixelAssinatura = assinaturaPixel;
      pixelEvento('Lead', 'lead_verde');
    }
    $('statusLead').textContent = avisar
      ? '✓ Pronto! A gente te chama no WhatsApp pra fechar.'
      : '✓ WhatsApp recebido — já fica registrado pra te chamarmos.';
    return true;
  } catch (_) {
    leadVerdeAssinatura = '';
    if (avisar) $('statusLead').textContent = 'Não consegui registrar agora — toca no botão verde do WhatsApp.';
    return false;
  }
}
async function pedirLigacao(){
  await registrarLeadVerde(true);
}
async function enviar() {
  pixelEvento('Contact', 'clique_whatsapp_verde');
  const janela = window.open('', '_blank');
  const plano = planoAtual();
  const registro = (async () => {
    if (telefoneValido('telefone')) await registrarLeadVerde(false);
    await fetch('/api/evento?' + parametrosLead('clique_whatsapp', plano), {keepalive: true});
  })();
  await Promise.race([registro, new Promise(r => setTimeout(r, 900))]);
  let msg = 'Olá! Consultei a viabilidade da NIO Fibra, deu via e quero fechar o plano ' + plano + '.';
  if ($('nome').value.trim()) msg += ' Meu nome é ' + $('nome').value.trim() + '.';
  if ($('telefone').value.trim()) msg += ' Meu WhatsApp: ' + $('telefone').value + '.';
  msg += ' Endereço: ' + enderecoMsg() + '. CEP: ' + $('cep').value + '.';
  if ($('cpf').value.trim()) msg += ' CPF: ' + $('cpf').value + '.';
  if ($('email').value.trim()) msg += ' E-mail: ' + $('email').value + '.';
  msg += ' Pode fazer a consulta de aprovação para mim?';
  if (MODO_VENDEDOR && fachadaIndicada) msg += ' Fachada indicada: ' + fachadaIndicada + '. CDO(s): ' + cdoesRota.join(', ') + '.';
  const url = 'https://wa.me/' + WHATSAPP_NUMERO + '?text=' + encodeURIComponent(msg);
  if (janela) janela.location.href = url; else window.location.href = url;
}
function enviarLead() {
  pixelEvento('Contact', 'clique_whatsapp_sem_via');
  const params = new URLSearchParams({
    tipo:'clique_lead', nome:$('nomeLead').value.trim(), telefone:$('telefoneLead').value,
    plano:'VERMELHO sem via - avisar quando chegar', cep:$('cep').value,
    cidade:cidadeAtual(), endereco:enderecoMsg(), fonte:FONTE
  });
  fetch('/api/evento?' + params.toString(), {keepalive:true});
  const msg = 'Olá! Consultei a NIO Fibra e ainda não tem viabilidade confirmada no meu endereço. ' +
    'Me avisa quando chegar? Telefone/WhatsApp: ' + $('telefoneLead').value +
    '. Endereço: ' + enderecoMsg() + '. CEP: ' + $('cep').value + '.';
  window.open('https://wa.me/' + WHATSAPP_NUMERO + '?text=' + encodeURIComponent(msg), '_blank');
}
function agendarRegistroVerde(){
  clearTimeout(leadVerdeTimer);
  leadVerdeTimer = setTimeout(() => { if (verdeAtivo) registrarLeadVerde(false); }, 600);
}
$('telefone').addEventListener('input', e => { formatarTelefone(e.target); agendarRegistroVerde(); });
$('nome').addEventListener('input', agendarRegistroVerde);
document.querySelectorAll('input[name="plano"]').forEach(campo =>
  campo.addEventListener('change', agendarRegistroVerde));
$('telefoneLead').addEventListener('input', e => formatarTelefone(e.target));
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
