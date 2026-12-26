"""Fluxo do radar: busca o arquivo do dia, entrega no Telegram e devolve as escolhas ao repositório."""

from datetime import date, time
import json
import logging
from typing import Callable

from venire import envios
from venire.datas import descrever
from venire.servicos import radar

log = logging.getLogger("venire")

Botoes = list[tuple[str, str]]
HORA_LIMITE = time(9, 0)   # a partir daqui, avisa se o radar do dia não saiu


def _enviar_uma_vez(deps, chave: str, texto: str, botoes: Botoes, enviar) -> int:
    with deps.banco() as conexao:
        if not envios.reservar(conexao, chave):
            return 0
    try:
        enviar(texto, botoes)
    except Exception:
        with deps.banco() as conexao:
            envios.liberar(conexao, chave)  # tenta de novo na próxima chamada
        raise
    return 1


def executar(deps, enviar: Callable[..., None]) -> dict:
    """Rota /cron/radar. Pode ser chamada várias vezes: cada dia é entregue uma vez só."""
    if not deps.notas:
        return {"enviados": 0, "motivo": "repositório das notas não configurado"}
    hoje = deps.hoje()
    exportadas = _exportar_pendentes(deps)
    try:
        texto = deps.notas().ler_se_existir(radar.caminho(hoje))
        if texto is None:
            raise radar.ErroRadar("o arquivo do dia não chegou.")
        do_dia = radar.interpretar(texto, hoje)
    except Exception as erro:
        # Antes do limite, só espera a próxima chamada (o arquivo pode estar a caminho).
        log.warning("Radar: %s", erro)
        enviados = 0
        if deps.hora_atual() >= HORA_LIMITE:
            enviados = _enviar_uma_vez(deps, f"radar-falha:{hoje}", f"⚠️ O radar de hoje não saiu: {erro}", [], enviar)
        return {"enviados": enviados, "exportadas": exportadas, "motivo": str(erro)}

    with deps.banco() as conexao:
        radar.guardar(conexao, hoje, texto)
        marcadas = radar.escolhas(conexao, hoje)
    enviados = _enviar_uma_vez(deps, f"radar:{hoje}", radar.texto_lista(do_dia, marcadas, descrever(hoje)),
                               radar.botoes_lista(do_dia, marcadas), enviar)
    return {"enviados": enviados, "itens": len(do_dia.itens), "exportadas": exportadas}


# ---------------------------------------------------------------- Comando e botões

def mostrar(deps, dia: date | None = None) -> tuple[str, Botoes]:
    """O radar de um dia, ou o mais recente (comando /radar)."""
    with deps.banco() as conexao:
        do_dia = radar.carregar(conexao, dia)
        if do_dia is None:
            return "📡 Ainda não há nenhum radar guardado.", []
        marcadas = radar.escolhas(conexao, do_dia.dia)
    return radar.texto_lista(do_dia, marcadas, descrever(do_dia.dia)), radar.botoes_lista(do_dia, marcadas)


def clicar(deps, acao: str, resto: str) -> tuple[str, Botoes]:
    """rl voltar à lista · rv ver o item · rq quero · rd depois · rx descartar."""
    dia_texto, _, item_id = resto.partition(":")
    try:
        dia = date.fromisoformat(dia_texto)
    except ValueError:
        return "Botão desconhecido.", []
    if acao == "rl":
        return mostrar(deps, dia)

    with deps.banco() as conexao:
        do_dia = radar.carregar(conexao, dia)
        item = do_dia.item(item_id) if do_dia else None
        if item is None:
            return "Esse item não está mais no radar.", []
        if acao == "rv":
            return radar.texto_item(item, radar.escolhas(conexao, dia).get(item_id, "")), radar.botoes_item(dia, item)
        radar.escolher(conexao, dia, item_id, radar.ESCOLHAS[acao[1]][0])

    # A escolha já está salva no banco. Se o GitHub falhar, a próxima rodada exporta de novo.
    try:
        _exportar(deps, dia)
    except Exception:
        log.exception("Radar: escolha salva, mas ainda não exportada")
    return mostrar(deps, dia)


def _exportar(deps, dia: date) -> None:
    """Grava no repositório todas as escolhas do dia (o arquivo inteiro sai do banco, então nada se perde)."""
    if not deps.notas:
        return
    with deps.banco() as conexao:
        atuais = radar.escolhas(conexao, dia)
    conteudo = json.dumps({"dia": dia.isoformat(), "escolhas": atuais}, ensure_ascii=False, indent=2) + "\n"
    deps.notas().gravar(radar.caminho_escolhas(dia), conteudo, f"Radar: escolhas de {dia.isoformat()}")
    with deps.banco() as conexao:
        radar.marcar_exportadas(conexao, dia, atuais)


def _exportar_pendentes(deps) -> int:
    with deps.banco() as conexao:
        dias = radar.dias_por_exportar(conexao)
    exportadas = 0
    for dia in dias:
        try:
            _exportar(deps, dia)
            exportadas += 1
        except Exception:
            log.exception("Radar: falha ao exportar as escolhas de %s", dia)
    return exportadas
