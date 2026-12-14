"""NIO Fibra — página de viabilidade com consulta DFV integrada.

O cliente digita CEP + número, a página consulta o DFV no servidor
(POST com sessão/CSRF, como o navegador faria), mostra se deu
viabilidade ali mesmo e, em seguida, pede só CPF, e-mail e plano.
O envio abre o WhatsApp do vendedor com tudo preenchido.

Deploy: qualquer host Python (Railway, Render, Fly.io).
  pip install flask requests gunicorn
  gunicorn app:app
"""
import html
import re
import time
from collections import Counter

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

DFV_URL = "https://nio-gc-tickets-production.up.railway.app/consultas/dfv/"
WHATSAPP = "5521967008881"
STATS = Counter()
EVENTOS = []
LEADS = []

def registrar(tipo, detalhe=""):
    STATS[tipo] += 1
    EVENTOS.append({"t": int(time.time()), "tipo": tipo, "detalhe": detalhe})
    del EVENTOS[:-500]


def consultar_dfv(cep: str) -> dict:
    """Consulta o DFV e devolve os campos estruturados do resultado."""
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (NIO Fibra viabilidade)"})
    r = s.get(DFV_URL, timeout=30)
    m = re.search(r'csrfmiddlewaretoken" value="([^"]+)"', r.text)
    if not m:
        return {"ok": False, "erro": "Não foi possível abrir a consulta."}
    r = s.post(
        DFV_URL,
        data={"csrfmiddlewaretoken": m.group(1), "cep": cep},
        headers={"Referer": DFV_URL},
        timeout=60,
    )
    texto = html.unescape(r.text)
    m = re.search(r'data-copy-text="([^"]+)"', texto)
    if not m:
        return {"ok": True, "viavel": False, "detalhe": "Sem fachadas para este CEP."}
    bruto = m.group(1).replace("*", "")

    def campo(rotulo):
        mm = re.search(rf"{rotulo}:\s*(.+)", bruto)
        return mm.group(1).strip() if mm else ""

    numeros = []
    mm = re.search(r"Números Disponíveis.*?:\s*\n([\s\S]+)$", bruto)
    if mm:
        numeros = [n.strip() for n in re.split(r"[,\n]", mm.group(1)) if n.strip()]
    # ~~numero~~ no DFV = fachada ocupada; nao indicar pro vendedor.
    livres = [n for n in numeros if not n.startswith("~~")]
    # CDOI (condominio) e CDOE (rua) sao rotas diferentes: capturar as duas.
    cdoes = re.findall(r"CDO[EI]?-\d+", campo("CDO(s)"))
    tem_cdoi = any(c.startswith("CDOI") for c in cdoes)
    tem_cdoe = any(c.startswith("CDOE") for c in cdoes)
    # Regra Diego 14/12: CDOE pode proximidade ate 150; CDOI so atende o
    # proprio condominio, proximidade nao abre venda. Rota mista ou sem
    # identificacao nao indica fachada vizinha (conferir antes de prometer).
    tipo_rota = "CDOI" if tem_cdoi else ("CDOE" if tem_cdoe else "CDO")
    pode_proximidade = tem_cdoe and not tem_cdoi
    return {
        "ok": True,
        "viavel": bool(livres),
        "endereco": campo("Endereço"),
        "bairro_cidade": campo("Bairro"),
        "classificacao": campo("Classificação"),
        "faixa_aprovacao": campo("Faixa de Aprovação"),
        "numeros": livres,
        "cdoes": cdoes,
        "tipo_rota": tipo_rota,
        "pode_proximidade": pode_proximidade,
        "hp_livres": len(livres),
        "resumo": bruto,
    }


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/viabilidade")
def api_viabilidade():
    cep = re.sub(r"\D", "", request.args.get("cep", ""))
    numero = request.args.get("numero", "").strip()
    if len(cep) != 8:
        return jsonify(ok=False, erro="CEP inválido."), 400
    try:
        resultado = consultar_dfv(f"{cep[:5]}-{cep[5:]}")
    except requests.RequestException:
        return jsonify(ok=False, erro="Consulta indisponível no momento."), 502
    if resultado.get("viavel") and numero:
        resultado["numero_na_lista"] = any(
            n.split()[0].strip(",") == numero for n in resultado["numeros"]
        )
        # Fachada indicada = livre mais proxima do numero do cliente
        # (distancia do numero; mesma paridade so desempata), nao a primeira da lista.
        try:
            alvo = int(numero)
            def dist(n):
                m = re.match(r"(\d+)", n)
                if not m:
                    return (9, 10**9)
                v = int(m.group(1))
                return (abs(v - alvo), 0 if v % 2 == alvo % 2 else 1)
            ordenadas = sorted(resultado["numeros"], key=dist)
            if resultado.get("numero_na_lista"):
                # Numero exato do cliente na fachada (vale CDOI e CDOE),
                # com HP livre: abre venda.
                resultado["fachada_indicada"] = numero
                resultado["fachadas_proximas"] = ordenadas[:10]
                resultado["motivo_bloqueio"] = ""
            elif not resultado.get("pode_proximidade"):
                # CDOI/condominio ou rota nao identificada: fachada do
                # vizinho nao instala aqui. Nao indicar, nao jogar venda.
                resultado["fachada_indicada"] = ""
                resultado["fachadas_proximas"] = []
                resultado["motivo_bloqueio"] = (
                    "CDOI/condominio: so abre se atender o proprio condominio"
                    if resultado.get("tipo_rota") == "CDOI"
                    else "rota nao identificada como CDOE: conferir antes de indicar"
                )
            elif ordenadas and dist(ordenadas[0])[0] <= 150:
                resultado["fachada_indicada"] = ordenadas[0]
                resultado["fachadas_proximas"] = ordenadas[:10]
                resultado["motivo_bloqueio"] = ""
            else:
                resultado["fachada_indicada"] = ""
                resultado["fachadas_proximas"] = []
                resultado["motivo_bloqueio"] = "fachada livre acima de 150: nao jogar venda"
        except ValueError:
            resultado["fachada_indicada"] = ""
            resultado["fachadas_proximas"] = []
            resultado["motivo_bloqueio"] = "numero nao numerico: conferir quadra/lote/complemento"
    deu = bool(resultado.get("viavel") and (resultado.get("numero_na_lista") or not numero))
    # Só conta consulta de cliente de verdade (vinda da página). Teste interno
    # direto na API (sem origem=site) não polui o painel/relatório.
    if request.args.get("origem") == "site":
        local = str(resultado.get("bairro_cidade", "") or "").strip()
        if not local:
            local = (request.args.get("bairro", "")[:40] + " " + request.args.get("cidade", "")[:40]).strip()
        fonte = request.args.get("fonte", "")[:20]
        registrar("consulta_verde" if deu else "consulta_vermelha",
                  (cep[:5] + " " + local + (" [" + fonte + "]" if fonte else ""))[:100])
    return jsonify(resultado)


@app.route("/api/evento")
def api_evento():
    tipo = request.args.get("tipo", "")[:40]
    if tipo in ("visita", "clique_whatsapp", "clique_lead", "ficha_consulta"):
        registrar(tipo, request.args.get("detalhe", "")[:80])
    if tipo in ("clique_whatsapp", "clique_lead"):
        novo = {"t": int(time.time()), "tipo": tipo,
            "nome": request.args.get("nome", "")[:80],
            "telefone": request.args.get("telefone", "")[:30],
            "plano": request.args.get("plano", "")[:80],
            "cep": request.args.get("cep", "")[:12],
            "cidade": request.args.get("cidade", "")[:80],
            "fonte": request.args.get("fonte", "")[:20]}
        # Mesmo telefone+CEP em 1h = mesmo lead, nao duplica no mapa.
        tel = re.sub(r"\D", "", novo["telefone"])
        duplicado = tel and any(
            re.sub(r"\D", "", l.get("telefone", "")) == tel
            and l.get("cep") == novo["cep"] and novo["t"] - l["t"] < 3600
            for l in LEADS)
        if not duplicado:
            LEADS.append(novo)
            del LEADS[:-200]
    return jsonify(ok=True)


@app.route("/api/stats")
def api_stats():
    consultas = STATS["consulta_verde"] + STATS["consulta_vermelha"]
    contatos = STATS["clique_whatsapp"]
    verde_sem_clique = sum(1 for l in LEADS if str(l.get("plano", "")).startswith("VERDE"))
    vermelho_lead = sum(1 for l in LEADS if str(l.get("plano", "")).startswith("VERMELHO"))
    return jsonify(
        visitas=STATS["visita"], consultas=consultas,
        verdes=STATS["consulta_verde"], vermelhas=STATS["consulta_vermelha"],
        contatos_whatsapp=contatos, leads_total=len(LEADS),
        verde_sem_clique=verde_sem_clique, vermelho_lead=vermelho_lead,
        taxa_consulta_pct=round(100 * consultas / STATS["visita"], 1) if STATS["visita"] else 0,
        taxa_contato_pct=round(100 * contatos / consultas, 1) if consultas else 0,
        ultimos=EVENTOS[-30:], leads=list(reversed(LEADS[-50:])),
    )


@app.route("/")
def index():
    return PAGINA

@app.route("/vendedor")
def vendedor():
    return PAGINA.replace("const MODO_VENDEDOR = false;", "const MODO_VENDEDOR = true;").replace("Infinity — Consulte a viabilidade NIO Fibra","Infinity Vendedor — Consulte e venda NIO Fibra").replace("<h1>Infinity</h1><p>NIO Fibra</p>","<h1>Infinity Vendedor</h1><p>NIO Fibra — consulte, venda e acompanhe. Comissão: 600 R$240 | 800 R$300 | 1G R$310 | mesh R$320. Instalou, recebeu na hora! CDOE: fachada livre até 150 pode indicar. CDOI/condomínio: só abre se atender o próprio condomínio, vizinho não instala. Confirme quadra/lote/complemento.</p>")


PAGINA = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Infinity — Consulte a viabilidade NIO Fibra</title>
<style>
body{font-family:system-ui,sans-serif;background:#061a33;color:#fff;margin:0;padding:20px}
.card{max-width:520px;margin:auto;background:#0b2a52;border-radius:16px;padding:24px}
h1{margin-top:0} label{display:block;margin:14px 0 4px;font-weight:700}
input,select{width:100%;padding:12px;border-radius:10px;border:0;font-size:1rem;box-sizing:border-box}
button{width:100%;padding:16px;margin-top:18px;border:0;border-radius:12px;font-size:1.1rem;font-weight:800;background:#ff7a00;color:#fff;cursor:pointer}
#resultado{margin-top:16px;padding:14px;border-radius:12px;display:none}
.ok{background:#0a5c2e}.nao{background:#7a1f1f}
.plano{background:#123a6e;border-radius:12px;padding:12px;margin:8px 0}
</style></head><body><div class="card">
<h1>Infinity</h1><p>NIO Fibra</p>
<div class="plano">600 mega — R$ 110/mês</div>
<div class="plano">800 mega — R$ 140/mês + chip de 15 GB GRÁTIS</div>
<div class="plano">1 giga — R$ 170/mês + chip GRÁTIS</div>
<p>Instalação grátis, modem Wi-Fi incluso, primeiro pagamento só em 30 dias. Instalou, já pode pedir seu chip grátis!<br><strong>São Paulo: 800 mega R$ 70, 1 giga R$ 85, 1 giga com rede mesh R$ 130!</strong></p>

<a href="#cep" onclick="document.getElementById('cep').focus()" style="display:block;text-align:center;background:#25d366;color:#fff;padding:16px;border-radius:12px;font-weight:800;text-decoration:none;margin:14px 0">Consultar e fechar hoje</a>
<label>Seu nome</label><input id="nomeTopo" placeholder="Nome">
<label>Seu WhatsApp (pra gente te chamar se der via)</label><input id="telefoneTopo" inputmode="tel" placeholder="(21) 99999-9999">
<label>CEP</label><input id="cep" inputmode="numeric" placeholder="00000-000">
<label>Número / Quadra / Lote / Bloco</label><input id="numero" placeholder="123 ou Qd 5 Lt 10 Bloco B"><label>Complemento / Casa / Bloco / Apartamento</label><input id="complemento" placeholder="Casa 2, apto, fundos">
<div id="endereco"></div>
<button onclick="consultar()">Consultar viabilidade</button>
<div id="resultado"></div>

<div id="fechar" style="display:none">
<label>Seu nome</label><input id="nome" placeholder="Nome completo">
<label>Seu telefone / WhatsApp</label><input id="telefone" inputmode="tel" placeholder="(21) 99999-9999">
<label>CPF</label><input id="cpf" inputmode="numeric" placeholder="000.000.000-00">
<label>E-mail</label><input id="email" type="email" placeholder="voce@email.com">
<label>Plano desejado</label>
<select id="plano">
<option>600 mega — R$ 110/mês</option>
<option>800 mega — R$ 140/mês + chip de 15 GB GRÁTIS</option>
<option>1 giga — R$ 170/mês + chip GRÁTIS</option>
<option>São Paulo: 800 mega — R$ 70/mês + chip GRÁTIS</option>
<option>São Paulo: 1 giga — R$ 85/mês + chip GRÁTIS</option>
<option>São Paulo: 1 giga com rede mesh — R$ 130/mês + chip GRÁTIS</option>
</select>
<button onclick="enviar()">Enviar e fechar pelo WhatsApp</button>
</div>

<div id="lead" style="display:none">
<label>Seu telefone / WhatsApp</label><input id="telefoneLead" inputmode="tel" placeholder="(21) 99999-9999">
<button onclick="enviarLead()">Me avisa quando chegar</button>
</div>
</div>
<script>
let dadosEndereco = {};
const MODO_VENDEDOR = false;
let fachadaIndicada = ''; let cdoesRota = [];
const FONTE = new URLSearchParams(location.search).get('fonte') || new URLSearchParams(location.search).get('utm_source') || '';
fetch('/api/evento?tipo=visita&detalhe=' + encodeURIComponent(FONTE));
const $ = id => document.getElementById(id);
$('cep').addEventListener('input', async e => {
  const cep = e.target.value.replace(/\\D/g,'');
  if (cep.length !== 8) return;
  try {
    const r = await fetch('https://viacep.com.br/ws/' + cep + '/json/');
    const d = await r.json();
    if (!d.erro) {
      dadosEndereco = d;
      $('endereco').innerHTML = '<p><strong>' + d.logradouro + '</strong> — ' +
        d.bairro + ', ' + d.localidade + '/' + d.uf + '</p>';
    }
  } catch (_) {}
});
async function consultar() {
  const cep = $('cep').value.replace(/\\D/g,'');
  const numero = ($('numero').value.match(/\d+/)||[''])[0];
  const box = $('resultado');
  box.style.display = 'block'; box.className = ''; box.textContent = 'Consultando…';
  const r = await fetch('/api/viabilidade?origem=site&cep=' + cep + '&numero=' + numero + '&cidade=' + encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||'')) + '&bairro=' + encodeURIComponent(dadosEndereco.bairro||'') + '&fonte=' + encodeURIComponent(FONTE));
  const d = await r.json();
  const deuVia = d.ok && d.viavel && (d.numero_na_lista || !numero);
  if (deuVia) { $('nome').value=$('nomeTopo').value; $('telefone').value=$('telefoneTopo').value; if($('telefoneTopo').value.replace(/\D/g,'').length>=10){fetch('/api/evento?tipo=clique_lead&nome='+encodeURIComponent($('nomeTopo').value)+'&telefone='+encodeURIComponent($('telefoneTopo').value)+'&cep='+encodeURIComponent($('cep').value)+'&cidade='+encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||''))+'&plano='+encodeURIComponent('VERDE sem clique - chamar cliente')+'&fonte='+encodeURIComponent(FONTE));} 
    box.className = 'ok';
    box.innerHTML = '<strong>✓ Tem viabilidade no seu endereço!</strong><br>' + d.endereco +
      '<br>Número confirmado na via: <strong>' + numero + '</strong>' + ($('complemento').value ? '<br>Complemento confirmado na via: <strong>' + $('complemento').value + '</strong>' : '') +
      '<br>Preencha abaixo para fechar. Em instantes entraremos em contato para confirmar seus dados, o plano escolhido e o CPF.';
    $('fechar').style.display = 'block';
    $('lead').style.display = 'none';
  } else if (MODO_VENDEDOR && d.ok && d.viavel && d.fachada_indicada) {
    // So vendedor: numero fora da fachada, mas rua tem via.
    fachadaIndicada = d.fachada_indicada; cdoesRota = d.cdoes || [];
    box.className = 'ok';
    box.innerHTML = '<strong>Número fora da fachada, mas a rua tem viabilidade.</strong><br>' +
      'Fachada indicada pra jogar no sistema: <strong>' + d.fachada_indicada + '</strong><br>' +
      'Fachadas livres mais próximas: ' + (d.fachadas_proximas || []).join(', ') + '<br>' +
      (cdoesRota.length ? 'CDO(s) da rota: ' + cdoesRota.join(', ') + '<br>' : '') +
      '<a target=_blank style="color:#fff" href=https://www.google.com/maps/search/' + encodeURIComponent((dadosEndereco.logradouro||'') + ' ' + $('numero').value + ' ' + (dadosEndereco.localidade||'')) + '>Ver no mapa</a><br>' +
      'Confirme quadra/lote/complemento do cliente e preencha a ficha abaixo. Não prometa instalação antes da auditoria confirmar o diâmetro.';
    $('nome').value = $('nomeTopo').value; $('telefone').value = $('telefoneTopo').value;
    $('fechar').style.display = 'block';
    $('lead').style.display = 'none';
  } else {
    fachadaIndicada = ''; cdoesRota = [];
    box.className = 'nao';
    box.innerHTML = '<strong>Ainda não tem viabilidade confirmada neste endereço.</strong><br>' +
      'Deixa seu telefone que a gente te avisa assim que chegar na sua rua.';
    $('fechar').style.display = 'none';
    $('lead').style.display = 'block';
    if($('telefoneTopo').value.replace(/\D/g,'').length>=10){$('telefoneLead').value=$('telefoneTopo').value;fetch('/api/evento?tipo=clique_lead&nome='+encodeURIComponent($('nomeTopo').value)+'&telefone='+encodeURIComponent($('telefoneTopo').value)+'&cep='+encodeURIComponent($('cep').value)+'&cidade='+encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||''))+'&plano='+encodeURIComponent('VERMELHO sem via - avisar quando chegar')+'&fonte='+encodeURIComponent(FONTE));}
  }
}
function enviar() {
  fetch('/api/evento?tipo=clique_whatsapp&nome='+encodeURIComponent($('nome').value)+'&telefone='+encodeURIComponent($('telefone').value)+'&plano='+encodeURIComponent($('plano').value)+'&cep='+encodeURIComponent($('cep').value)+'&cidade='+encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||''))+'&fonte='+encodeURIComponent(FONTE));
  const msg = 'Olá! Consultei a viabilidade da NIO Fibra, deu via e quero fechar. ' +
    'Nome: ' + $('nome').value + '. Telefone/WhatsApp: ' + $('telefone').value +
    '. Endereço: ' + (dadosEndereco.logradouro || '') + ', ' + $('numero').value + ' ' + $('complemento').value +
    ' - ' + (dadosEndereco.bairro || '') + ', ' +
    (dadosEndereco.localidade || '') + '/' + (dadosEndereco.uf || '') +
    '. CEP: ' + $('cep').value + '. CPF: ' + $('cpf').value +
    '. E-mail: ' + $('email').value + '. Plano desejado: ' + $('plano').value +
    '. Pode fazer a consulta de aprovação para mim?' + (fachadaIndicada ? ' Fachada indicada (numero do cliente fora da lista): ' + fachadaIndicada + '. CDO(s) da rota: ' + cdoesRota.join(', ') + '.' : '');
  window.open('https://wa.me/""" + WHATSAPP + """?text=' + encodeURIComponent(msg), '_blank');
}
function enviarLead() {
  fetch('/api/evento?tipo=clique_lead&telefone='+encodeURIComponent($('telefoneLead').value)+'&cep='+encodeURIComponent($('cep').value)+'&cidade='+encodeURIComponent((dadosEndereco.localidade||'')+'/'+(dadosEndereco.uf||'')));
  const msg = 'Olá! Consultei a NIO Fibra e ainda não tem viabilidade no meu endereço. ' +
    'Me avisa quando chegar? Telefone/WhatsApp: ' + $('telefoneLead').value +
    '. Endereço: ' + (dadosEndereco.logradouro || '') + ', ' + $('numero').value + ' ' + $('complemento').value +
    ' - ' + (dadosEndereco.bairro || '') + ', ' +
    (dadosEndereco.localidade || '') + '/' + (dadosEndereco.uf || '') +
    '. CEP: ' + $('cep').value + '.';
  window.open('https://wa.me/""" + WHATSAPP + """?text=' + encodeURIComponent(msg), '_blank');
}
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
