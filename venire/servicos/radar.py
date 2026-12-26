"""Radar (fase 11): itens curados fora do Venire, entregues no Telegram com botões.

Quem pesquisa e escolhe os itens é um agente externo. Ele grava um arquivo por dia no
repositório privado das notas (`_radar/AAAA-MM-DD.json`), e o Venire só entrega e registra
as escolhas. O assunto do radar vem no próprio arquivo: nada sobre ele fica neste código.

A pasta `_radar` fica fora de `_fontes` (que o filtro de ideias importa) e usa .json
(a tarefa do Windows só copia .md para o vault), então não se mistura com as outras fases.
"""

from dataclasses import dataclass
from datetime import date
import json
import re

PASTA = "_radar"
MAX_ITENS = 15           # cabe em uma mensagem do Telegram (4.096 caracteres) e em uma leitura rápida
LIMITE_TEXTO = 4000

# código do botão → (nome gravado no arquivo de escolhas, marca na lista, rótulo do botão)
ESCOLHAS = {
    "q": ("quero", "✅", "✅ Quero"),
    "d": ("depois", "⏳", "⏳ Depois"),
    "x": ("descartar", "🗑️", "🗑️ Descartar"),
}
MARCAS = {nome: marca for nome, marca, _ in ESCOLHAS.values()}


class ErroRadar(Exception):
    pass


SQL_TABELAS = """
CREATE TABLE IF NOT EXISTS radar_dias (
    dia DATE PRIMARY KEY,
    dados JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS radar_escolhas (
    dia DATE NOT NULL,
    item VARCHAR(40) NOT NULL,
    escolha VARCHAR(12) NOT NULL,
    escolhido_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    exportada BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (dia, item)
);
"""


@dataclass
class Item:
    id: str
    titulo: str
    grupo: str = ""
    origem: str = ""
    nota: int | None = None
    detalhes: str = ""       # uma linha: local, valor, prazo
    a_favor: str = ""
    contra: str = ""
    link: str = ""

    @property
    def nome(self) -> str:
        return f"{self.titulo} · {self.origem}" if self.origem else self.titulo


@dataclass
class Radar:
    dia: date
    titulo: str
    resumo: str
    itens: list[Item]
    ignorados: int = 0       # itens com problema no arquivo (o texto avisa)

    def item(self, item_id: str) -> Item | None:
        return next((i for i in self.itens if i.id == item_id), None)


# ---------------------------------------------------------------- Leitura do arquivo

def caminho(dia: date) -> str:
    return f"{PASTA}/{dia.isoformat()}.json"


def caminho_escolhas(dia: date) -> str:
    return f"{PASTA}/escolhas/{dia.isoformat()}.json"


def _linha(valor, limite: int) -> str:
    texto = " ".join(str(valor or "").split())
    return texto if len(texto) <= limite else texto[:limite - 1].rstrip() + "…"


def interpretar(texto: str, dia: date) -> Radar:
    """Valida o arquivo do dia. Item com problema é pulado; arquivo quebrado gera ErroRadar."""
    try:
        dados = json.loads(texto)
    except ValueError as erro:
        raise ErroRadar(f"o arquivo não é um JSON válido ({erro}).") from erro
    if not isinstance(dados, dict) or not isinstance(dados.get("itens"), list):
        raise ErroRadar('o arquivo precisa ter a lista "itens".')

    itens: list[Item] = []
    vistos: set[str] = set()
    ignorados = 0
    for bruto in dados["itens"]:
        item = _ler_item(bruto)
        if item is None or item.id in vistos:
            ignorados += 1
            continue
        vistos.add(item.id)
        itens.append(item)
    ignorados += max(0, len(itens) - MAX_ITENS)
    return Radar(dia, _linha(dados.get("titulo"), 80) or "📡 Radar de hoje",
                 _linha(dados.get("resumo"), 300), itens[:MAX_ITENS], ignorados)


def _ler_item(bruto) -> Item | None:
    if not isinstance(bruto, dict):
        return None
    item_id = str(bruto.get("id") or "")
    titulo = _linha(bruto.get("titulo"), 90)
    # O id vai no botão do Telegram, que só aceita 64 caracteres.
    if not re.fullmatch(r"[a-z0-9-]{1,40}", item_id) or not titulo:
        return None
    nota = bruto.get("nota")
    link = str(bruto.get("link") or "").strip()
    return Item(
        id=item_id, titulo=titulo,
        grupo=_linha(bruto.get("grupo"), 40),
        origem=_linha(bruto.get("origem"), 50),
        nota=nota if isinstance(nota, int) and not isinstance(nota, bool) and 0 <= nota <= 100 else None,
        detalhes=_linha(bruto.get("detalhes"), 120),
        a_favor=_linha(bruto.get("a_favor"), 500),
        contra=_linha(bruto.get("contra"), 500),
        link=link if re.fullmatch(r"https://\S{1,500}", link) else "",
    )


# ---------------------------------------------------------------- Banco

def criar_tabela(conexao) -> None:
    conexao.execute(SQL_TABELAS)


def guardar(conexao, dia: date, texto: str) -> None:
    conexao.execute("INSERT INTO radar_dias (dia, dados) VALUES (%s, %s) "
                    "ON CONFLICT (dia) DO UPDATE SET dados = EXCLUDED.dados", (dia, texto))


def carregar(conexao, dia: date | None = None) -> Radar | None:
    """O radar de um dia, ou o mais recente se `dia` for None."""
    if dia:
        linha = conexao.execute("SELECT dia, dados FROM radar_dias WHERE dia = %s", (dia,)).fetchone()
    else:
        linha = conexao.execute("SELECT dia, dados FROM radar_dias ORDER BY dia DESC LIMIT 1").fetchone()
    return interpretar(json.dumps(linha[1]), linha[0]) if linha else None


def escolher(conexao, dia: date, item_id: str, escolha: str) -> None:
    conexao.execute(
        "INSERT INTO radar_escolhas (dia, item, escolha) VALUES (%s, %s, %s) "
        "ON CONFLICT (dia, item) DO UPDATE SET escolha = EXCLUDED.escolha, escolhido_em = NOW(), exportada = FALSE",
        (dia, item_id, escolha))


def escolhas(conexao, dia: date) -> dict[str, str]:
    return dict(conexao.execute("SELECT item, escolha FROM radar_escolhas WHERE dia = %s ORDER BY item",
                                (dia,)).fetchall())


def dias_por_exportar(conexao) -> list[date]:
    return [d for (d,) in conexao.execute(
        "SELECT DISTINCT dia FROM radar_escolhas WHERE NOT exportada ORDER BY dia").fetchall()]


def marcar_exportadas(conexao, dia: date, gravadas: dict[str, str]) -> None:
    """Só marca o que foi mesmo gravado: um clique feito no meio do caminho continua pendente."""
    for item_id, escolha in gravadas.items():
        conexao.execute("UPDATE radar_escolhas SET exportada = TRUE WHERE dia = %s AND item = %s AND escolha = %s",
                        (dia, item_id, escolha))


# ---------------------------------------------------------------- Textos

def texto_lista(radar: Radar, marcadas: dict[str, str], data_extenso: str) -> str:
    linhas = [f"{radar.titulo} ({data_extenso})"]
    if radar.resumo:
        linhas.append(radar.resumo)
    if not radar.itens and not radar.resumo:
        linhas.append("Nada novo que valha a pena hoje.")
    grupo = None
    for numero, item in enumerate(radar.itens, 1):
        if item.grupo != grupo:
            grupo = item.grupo
            linhas += ["", grupo] if grupo else [""]
        marca = f"{MARCAS[marcadas[item.id]]} " if marcadas.get(item.id) in MARCAS else ""
        nota = f"[{item.nota}] " if item.nota is not None else ""
        linhas.append(f"{marca}{numero}. {nota}{item.nome}")
        if item.detalhes:
            linhas.append(f"    {item.detalhes}")
    if radar.ignorados:
        linhas += ["", f"⚠️ {radar.ignorados} item(ns) ficaram de fora: problema no arquivo ou acima do limite."]
    if radar.itens:
        linhas += ["", "Toque em um item para ver os detalhes e escolher."]
    return "\n".join(linhas)[:LIMITE_TEXTO]


def botoes_lista(radar: Radar, marcadas: dict[str, str]) -> list[tuple[str, str]]:
    botoes = []
    for numero, item in enumerate(radar.itens, 1):
        marca = f"{MARCAS[marcadas[item.id]]} " if marcadas.get(item.id) in MARCAS else ""
        botoes.append((_linha(f"{marca}{numero}. {item.nome}", 60), f"rv:{radar.dia}:{item.id}"))
    return botoes


def texto_item(item: Item, escolha: str = "") -> str:
    nota = f" [{item.nota}]" if item.nota is not None else ""
    linhas = [f"{item.nome}{nota}"]
    if item.detalhes:
        linhas.append(item.detalhes)
    if item.a_favor:
        linhas += ["", f"👍 {item.a_favor}"]
    if item.contra:
        linhas += ["", f"👎 {item.contra}"]
    if item.link:
        linhas += ["", item.link]
    if escolha in MARCAS:
        linhas += ["", f"{MARCAS[escolha]} Sua escolha: {escolha}"]
    return "\n".join(linhas)


def botoes_item(dia: date, item: Item) -> list[tuple[str, str]]:
    botoes = [(rotulo, f"r{codigo}:{dia}:{item.id}") for codigo, (_, _, rotulo) in ESCOLHAS.items()]
    return botoes + [("⬅️ Voltar à lista", f"rl:{dia}")]
