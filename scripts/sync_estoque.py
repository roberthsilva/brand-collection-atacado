#!/usr/bin/env python3
"""Sincroniza o campo "esgotado" do data.js com a loja de referência no Vendizap.

Uso:
    python scripts/sync_estoque.py                simulação (padrão), não altera nada
    python scripts/sync_estoque.py --apply        grava data.js e o mapa
    python scripts/sync_estoque.py --salvar-mapa  grava só o mapa
    --forcar   permite mudar mais de 30% dos produtos de uma vez

Saída 0 = ok; 2 = abortado por uma trava de segurança (nada é gravado).
"""
import argparse
import collections
import gzip
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_JS = os.path.join(RAIZ, "data.js")
MAPA = os.path.join(RAIZ, "scripts", "mapa_estoque.json")

LOJA = "brandcollectionfabricasp"
API = "https://app.vendizap.com/webservice"
PAUSA = 0.5            # segundos entre páginas
TENTATIVAS = 4
TIMEOUT = 30
MAX_PAGINAS = 300
MIN_PROPORCAO = 0.70   # contra a execução anterior (guardada no mapa)
MAX_MUDANCA = 0.30
MAX_SEM_CAMPO = 0.05


class Abortar(Exception):
    pass


def post(caminho, corpo):
    cabecalhos = {
        "User-Agent": "Mozilla/5.0 (compatible; sync-estoque/1.0)",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
        "Origin": f"https://{LOJA}.vendizap.com",
        "Referer": f"https://{LOJA}.vendizap.com/",
    }
    erro = None
    for tentativa in range(TENTATIVAS):
        try:
            req = urllib.request.Request(API + caminho, json.dumps(corpo).encode(), cabecalhos)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                bruto = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    bruto = gzip.decompress(bruto)
            return json.loads(bruto)
        except Exception as e:  # rede, HTTP ou JSON inválido
            erro = e
            if tentativa + 1 < TENTATIVAS:
                time.sleep(3 * 2 ** tentativa)
    raise Abortar(f"falha em {caminho} após {TENTATIVAS} tentativas: {erro}")


def baixar_vendizap():
    loja = post("/tabela/subdominio", {"subdominio": LOJA, "dominioProprio": 0})
    uid = loja.get("id")
    if isinstance(uid, dict):
        uid = uid.get("$oid")
    if not uid:
        raise Abortar("não encontrei o id da loja")

    produtos, categorias = {}, {}
    declarado = paginas = 0

    def percorrer(tipo, chave, fim_chave):
        """A vitrine separa a listagem geral das promoções; é preciso ler as duas."""
        nonlocal declarado, paginas
        vistos = set()
        for pagina in range(MAX_PAGINAS):
            corpo = {
                "idUsuario": uid, "textoPesquisa": "", "categoria": [], "isTabela": True,
                "permiteCache": False, "tipoCache": "geral", "isMobile": False,
                "paginaGerais": pagina if tipo == "gerais" else 0,
                "paginaPromocoes": pagina if tipo == "promocoes" else 0,
            }
            if pagina:
                corpo["tipoListagem"] = tipo
            r = post("/Vitrine/carregarVitrine", corpo)
            paginas += 1
            try:
                listas = r["listas"]
                lista = listas.get(chave) or []
                fim = r["status"][fim_chave]
            except (KeyError, TypeError, AttributeError):
                raise Abortar(f"resposta inesperada na página {pagina} ({tipo})")
            if pagina == 0 and tipo == "gerais":
                declarado = int(r.get("quantidadePaginacao") or 0)
                for c in r.get("categorias") or []:
                    categorias[c["id"]["$oid"]] = c["nome"].strip()
            # inclui destaques e mais vendidos, que não aparecem na listagem geral
            for itens in listas.values():
                for p in itens or []:
                    produtos[p["_id"]] = p
            vistos.update(p["_id"] for p in lista)
            time.sleep(PAUSA)
            if fim or not lista:
                return len(vistos)
        raise Abortar(f"paginação não terminou ({tipo})")

    gerais = percorrer("gerais", "listaGaleria", "fimGerais")
    percorrer("promocoes", "listaPromocoes", "fimPromocoes")
    if not gerais or gerais < 0.95 * declarado:
        raise Abortar(f"lista incompleta: {gerais} de {declarado} produtos")
    return produtos, categorias, paginas


def campo_presente(p):
    if "controle_estoque" not in p:
        return False
    if not p["controle_estoque"]:
        return True
    e = p.get("estoque") or {}
    return e.get("_produto") is not None or bool(e.get("combinacoes"))


def positivo(valor):
    if isinstance(valor, list):
        valor = valor[0] if valor else 0
    try:
        return float(valor or 0) > 0
    except (TypeError, ValueError):
        return False


def esta_esgotado(p):
    """Mesma regra que a vitrine usa para decidir se o produto está disponível."""
    e = p.get("estoque")
    if p.get("controle_estoque") and e:
        if e.get("_produto") is not None:
            return not positivo(e["_produto"])
        if e.get("combinacoes"):
            return not any(positivo(c.get("_quantidade")) for c in e["combinacoes"])
    return False


def normalizar(texto):
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z]+|\d+", t))


def numeros(nome_normalizado):
    return sorted(re.findall(r"\d+", nome_normalizado))


def casar(nossos, deles, categorias, mapa_antigo):
    """Retorna {nosso_id: {"vz": [ids], "nome": ..., "vz_nomes": [...]}}."""
    nomes = {i: normalizar(p.get("descricao")) for i, p in deles.items()}
    indices = [collections.defaultdict(list) for _ in range(3)]
    chaves = [lambda n: n, lambda n: " ".join(sorted(n.split())), lambda n: n.replace(" ", "")]
    for i, n in nomes.items():
        for indice, chave in zip(indices, chaves):
            indice[chave(n)].append(i)

    def cats(i):
        return {categorias.get(c.get("$oid")) for c in deles[i].get("categorias") or []}

    # Aprende a equivalência entre as nossas categorias e as deles.
    votos = collections.defaultdict(collections.Counter)
    for p in nossos:
        c = indices[0].get(normalizar(p["name"]), [])
        if len(c) == 1:
            votos[p["category"]].update(cats(c[0]))
    equivale = {
        nossa: {k for k, v in cont.items() if v >= 2 and v >= 0.05 * sum(cont.values())}
        for nossa, cont in votos.items()
    }

    repetidos = collections.defaultdict(set)
    for p in nossos:
        repetidos[normalizar(p["name"])].add(p["category"])

    resultado = {}
    for p in nossos:
        nome = normalizar(p["name"])
        if not nome:
            continue
        antigo = mapa_antigo.get(p["id"])
        # O vínculo salvo vale enquanto o nosso nome não mudar e o deles
        # continuar existindo com os mesmos números.
        if antigo and antigo.get("nome") == nome and all(
            i in nomes and numeros(nomes[i]) == numeros(n)
            for i, n in zip(antigo["vz"], antigo["vz_nomes"])
        ):
            resultado[p["id"]] = antigo
            continue
        candidatos = []
        for indice, chave in zip(indices, chaves):
            candidatos = [i for i in indice.get(chave(nome), []) if numeros(nomes[i]) == numeros(nome)]
            if candidatos:
                break
        da_categoria = [i for i in candidatos if cats(i) & equivale.get(p["category"], set())]
        if len(candidatos) > 1 and da_categoria:
            candidatos = da_categoria
        if len(repetidos[nome]) > 1:  # mesmo nome em categorias diferentes nossas
            candidatos = da_categoria
        descricao = normalizar(p.get("description"))
        if len(candidatos) > 1 and descricao:
            iguais = [i for i in candidatos if normalizar(deles[i].get("detalhes")) == descricao]
            candidatos = iguais or candidatos
        if candidatos:
            ids = sorted(candidatos)
            resultado[p["id"]] = {"vz": ids, "nome": nome, "vz_nomes": [nomes[i] for i in ids]}
    return resultado


def ler_catalogo():
    with open(DATA_JS, "rb") as f:
        texto = f.read().decode("utf-8")
    try:
        dados = json.loads(texto[texto.index("{"):texto.rindex("}") + 1])
        assert dados["products"]
    except Exception as e:
        raise Abortar(f"data.js ilegível: {e}")
    return texto, dados


def alterar_texto(texto, mudancas):
    """Troca só o valor de "esgotado" dos ids indicados; o resto fica intacto."""
    for pid, novo in mudancas.items():
        marca = '"id":' + json.dumps(pid) + ","
        if texto.count(marca) != 1:
            raise Abortar(f"id {pid} não localizado de forma única no data.js")
        inicio = texto.index(marca) + len(marca)
        fim = texto.find('"id":"', inicio)
        fim = len(texto) if fim < 0 else fim
        trecho, n = re.subn(r'"esgotado":(?:true|false)', '"esgotado":' + ("true" if novo else "false"),
                            texto[inicio:fim])
        if n != 1:
            raise Abortar(f"campo esgotado não encontrado para {pid}")
        texto = texto[:inicio] + trecho + texto[fim:]
    return texto


def gravar(caminho, conteudo):
    with open(caminho + ".tmp", "wb") as f:
        f.write(conteudo.encode("utf-8"))
    os.replace(caminho + ".tmp", caminho)


def executar(args):
    inicio = time.time()
    texto, dados = ler_catalogo()
    nossos = dados["products"]
    anterior = {}
    if os.path.exists(MAPA):
        with open(MAPA, encoding="utf-8") as f:
            anterior = json.load(f)

    deles, categorias, paginas = baixar_vendizap()

    if len(deles) < MIN_PROPORCAO * anterior.get("total_vendizap", 0):
        raise Abortar(f"Vendizap devolveu {len(deles)} produtos; antes eram {anterior['total_vendizap']}")
    sem_campo = sum(not campo_presente(p) for p in deles.values())
    if sem_campo > MAX_SEM_CAMPO * len(deles):
        raise Abortar(f"campo de estoque ausente em {sem_campo} produtos")

    mapa_antigo = anterior.get("produtos", {})
    mapa = casar(nossos, deles, categorias, mapa_antigo)
    ainda_existem = [p["id"] for p in nossos if p["id"] in mapa_antigo]
    if sum(i in mapa for i in ainda_existem) < MIN_PROPORCAO * len(ainda_existem):
        raise Abortar("muitos vínculos do mapa deixaram de casar")

    mudancas, divergentes, avaliados = {}, 0, 0
    for p in nossos:
        v = mapa.get(p["id"])
        if not v:
            continue
        status = {esta_esgotado(deles[i]) if campo_presente(deles[i]) else None for i in v["vz"]}
        if len(status) != 1 or None in status:
            divergentes += 1
            continue
        avaliados += 1
        novo = status.pop()
        if bool(p.get("esgotado")) != novo:
            mudancas[p["id"]] = novo

    para_esgotado = sum(mudancas.values())
    print(f"Vendizap: {len(deles)} produtos ({sum(map(esta_esgotado, deles.values()))} esgotados), {paginas} páginas")
    print(f"Nosso catálogo: {len(nossos)} | casados: {len(mapa)} | sem par: {len(nossos) - len(mapa)}"
          f" | ambíguos/sem estoque: {divergentes}")
    print(f"Mudanças: {para_esgotado} para esgotado, {len(mudancas) - para_esgotado} para disponível")
    por_id = {p["id"]: p for p in nossos}
    for pid, novo in list(mudancas.items())[:20]:
        print(f"  {pid} {'ESGOTADO  ' if novo else 'DISPONÍVEL'} {por_id[pid]['name'].strip()}")
    if len(mudancas) > 20:
        print(f"  ... e mais {len(mudancas) - 20}")

    if avaliados and len(mudancas) > MAX_MUDANCA * avaliados and not args.forcar:
        raise Abortar(f"{len(mudancas)} de {avaliados} mudariam de status (limite 30%); use --forcar se for esperado")

    novo_texto = alterar_texto(texto, mudancas)
    if args.apply and mudancas:
        gravar(DATA_JS, novo_texto)
        print("data.js atualizado.")
    if args.apply or args.salvar_mapa:
        # ids do admin que sumiram do catálogo saem do mapa
        gravar(MAPA, json.dumps({"total_vendizap": len(deles), "produtos": mapa},
                                ensure_ascii=False, indent=0, sort_keys=True) + "\n")
    if not args.apply:
        print("Simulação: data.js não foi alterado.")
    print(f"Tempo: {time.time() - inicio:.0f}s")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modo = ap.add_mutually_exclusive_group()
    modo.add_argument("--dry-run", action="store_true", help="só relatório (padrão)")
    modo.add_argument("--apply", action="store_true", help="grava data.js")
    ap.add_argument("--salvar-mapa", action="store_true", help="grava scripts/mapa_estoque.json")
    ap.add_argument("--forcar", action="store_true", help="ignora o limite de 30%% de mudanças")
    for fluxo in (sys.stdout, sys.stderr):
        fluxo.reconfigure(encoding="utf-8", errors="replace")
    try:
        executar(ap.parse_args())
    except Abortar as e:
        print(f"ABORTADO (nada foi gravado): {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
