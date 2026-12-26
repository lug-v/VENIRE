"""Fase 11: radar diário. Entrega única, botões, escolhas e falhas. Referência: terça, 05/01/2027."""

from datetime import date, time
import json
import os

from fastapi.testclient import TestClient
import httpx
import psycopg
import pytest

from api import index
from tests.banco_teste import recriar_tabelas
from venire.banco import conectar
from venire.nucleo import radar as fluxo
from venire.nucleo.respostas import Dependencias, processar_botao, processar_texto
from venire.servicos import radar
from venire.servicos.notas import ErroNotas, RepositorioNotas

DIA = date(2027, 1, 5)
URL_TESTE = os.getenv("TEST_DATABASE_URL", "")
com_banco = pytest.mark.skipif(not URL_TESTE, reason="precisa de TEST_DATABASE_URL")


def arquivo(itens=None, **extra) -> str:
    itens = itens if itens is not None else [
        {"id": "curso-sql-1", "grupo": "Cursos", "nota": 82, "titulo": "Curso de SQL", "origem": "Escola X",
         "detalhes": "Online · grátis", "a_favor": "Tem certificado", "contra": "Só em inglês",
         "link": "https://exemplo.com/sql"},
        {"id": "evento-2", "grupo": "Eventos", "nota": 70, "titulo": "Encontro de dados"},
    ]
    return json.dumps({"titulo": "📡 Radar de teste", "resumo": "2 novidades", "itens": itens, **extra})


# ---------------------------------------------------------------- Leitura do arquivo (sem banco)

def test_interpreta_o_arquivo():
    r = radar.interpretar(arquivo(), DIA)
    assert [i.id for i in r.itens] == ["curso-sql-1", "evento-2"] and r.ignorados == 0
    assert r.item("curso-sql-1").nome == "Curso de SQL · Escola X"


@pytest.mark.parametrize("ruim", [
    {"id": "Com Espaço", "titulo": "x"}, {"id": "a" * 41, "titulo": "x"}, {"id": "../fora", "titulo": "x"},
    {"id": "sem-titulo"}, "texto solto", {"id": "bom", "titulo": "repetido"},
])
def test_item_com_problema_e_pulado_sem_derrubar_os_outros(ruim):
    r = radar.interpretar(arquivo([{"id": "bom", "titulo": "Bom"}, ruim]), DIA)
    assert [i.id for i in r.itens] == ["bom"] and r.ignorados == 1
    assert "⚠️ 1 item" in radar.texto_lista(r, {}, "terça")


@pytest.mark.parametrize("texto", ["{quebrado", "[]", '{"itens": "x"}'])
def test_arquivo_invalido(texto):
    with pytest.raises(radar.ErroRadar):
        radar.interpretar(texto, DIA)


def test_so_aceita_link_https_e_nota_valida():
    r = radar.interpretar(arquivo([{"id": "a", "titulo": "A", "link": "javascript:alert(1)", "nota": 999}]), DIA)
    assert r.itens[0].link == "" and r.itens[0].nota is None


def test_limites_do_telegram():
    itens = [{"id": f"{'x' * 37}-{n:02d}", "titulo": "T" * 300, "origem": "O" * 300, "detalhes": "D" * 300, "nota": 100}
             for n in range(20)]
    r = radar.interpretar(arquivo(itens), DIA)
    assert len(r.itens) == radar.MAX_ITENS and r.ignorados == 5
    assert len(radar.texto_lista(r, {}, "terça, 05/01")) <= 4096
    dados = [d for _, d in radar.botoes_lista(r, {}) + radar.botoes_item(DIA, r.itens[0])]
    assert max(len(d.encode()) for d in dados) <= 64
    cheio = radar.interpretar(arquivo([{**itens[0], "a_favor": "F" * 900, "contra": "C" * 900,
                                        "link": "https://x.com/" + "l" * 480}]), DIA)
    assert len(radar.texto_item(cheio.itens[0], "quero")) <= 4096


def test_dia_sem_itens_diz_que_nao_ha_nada():
    r = radar.interpretar(json.dumps({"itens": []}), DIA)
    assert "Nada novo" in radar.texto_lista(r, {}, "terça") and radar.botoes_lista(r, {}) == []


def test_ler_se_existir_diferencia_ausente_de_erro():
    def repo(codigo):
        return RepositorioNotas("ghp_x", "r/r", cliente=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(codigo))))
    assert repo(404).ler_se_existir("a.json") is None
    with pytest.raises(ErroNotas):
        repo(401).ler_se_existir("a.json")


def test_rota_exige_senha(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("VENIRE_SECRET", "senha")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(index.radar, "executar", lambda deps, enviar: {"enviados": 1})
    cliente = TestClient(index.app)
    assert cliente.get("/cron/radar").status_code == 401
    assert cliente.get("/cron/radar?chave=senha").json() == {"ok": True, "enviados": 1}


def test_sem_repositorio_configurado_nao_faz_nada():
    deps = Dependencias(ia=lambda: None, banco=lambda: None)
    assert fluxo.executar(deps, lambda *a: pytest.fail("não devia enviar"))["enviados"] == 0


# ---------------------------------------------------------------- Fluxo completo (banco real)

class RepoFalso:
    def __init__(self):
        self.arquivos: dict[str, str] = {}
        self.fora_do_ar = False

    def ler_se_existir(self, caminho):
        if self.fora_do_ar:
            raise ErroNotas("GitHub respondeu 500")
        return self.arquivos.get(caminho)

    def gravar(self, caminho, conteudo, mensagem):
        if self.fora_do_ar:
            raise ErroNotas("GitHub respondeu 500")
        self.arquivos[caminho] = conteudo

    def escolhas(self):
        return json.loads(self.arquivos[radar.caminho_escolhas(DIA)])["escolhas"]


@pytest.fixture
def cena():
    recriar_tabelas(URL_TESTE)
    repo, relogio, enviadas = RepoFalso(), {"hora": time(7, 0)}, []
    deps = Dependencias(ia=lambda: None, banco=lambda: conectar(URL_TESTE), notas=lambda: repo,
                        hoje=lambda: DIA, hora_atual=lambda: relogio["hora"])
    return deps, repo, relogio, enviadas, lambda texto, botoes=None: enviadas.append((texto, botoes))


@com_banco
def test_entrega_uma_vez_so(cena):
    deps, repo, _, enviadas, enviar = cena
    assert fluxo.executar(deps, enviar)["enviados"] == 0 and enviadas == []   # ainda não chegou
    repo.arquivos["_radar/2027-01-05.json"] = arquivo()
    assert fluxo.executar(deps, enviar)["enviados"] == 1
    assert fluxo.executar(deps, enviar)["enviados"] == 0
    texto, botoes = enviadas[0]
    assert "📡 Radar de teste (terça-feira, 05/01)" in texto or "📡 Radar de teste (terça, 05/01)" in texto
    assert "1. [82] Curso de SQL · Escola X" in texto and "Eventos" in texto
    assert botoes[0][1] == "rv:2027-01-05:curso-sql-1"


@com_banco
def test_avisa_uma_vez_quando_o_arquivo_nao_chega(cena):
    deps, repo, relogio, enviadas, enviar = cena
    relogio["hora"] = time(9, 0)
    fluxo.executar(deps, enviar)
    fluxo.executar(deps, enviar)
    assert len(enviadas) == 1 and "não saiu" in enviadas[0][0]
    repo.arquivos["_radar/2027-01-05.json"] = arquivo()   # chegou atrasado: entrega mesmo assim
    assert fluxo.executar(deps, enviar)["enviados"] == 1


@com_banco
def test_ver_escolher_e_mudar_de_ideia(cena):
    deps, repo, _, _, enviar = cena
    repo.arquivos["_radar/2027-01-05.json"] = arquivo()
    fluxo.executar(deps, enviar)
    detalhe = processar_botao("rv:2027-01-05:curso-sql-1", deps)
    assert "👍 Tem certificado" in detalhe.texto and "https://exemplo.com/sql" in detalhe.texto
    assert [d for _, d in detalhe.botoes] == ["rq:2027-01-05:curso-sql-1", "rd:2027-01-05:curso-sql-1",
                                              "rx:2027-01-05:curso-sql-1", "rl:2027-01-05"]
    lista = processar_botao("rq:2027-01-05:curso-sql-1", deps)
    assert "✅ 1. [82] Curso de SQL" in lista.texto and repo.escolhas() == {"curso-sql-1": "quero"}
    processar_botao("rx:2027-01-05:curso-sql-1", deps)
    processar_botao("rd:2027-01-05:evento-2", deps)
    assert repo.escolhas() == {"curso-sql-1": "descartar", "evento-2": "depois"}
    assert "🗑️ 1." in processar_texto("/radar", deps).texto


@com_banco
def test_github_fora_do_ar_nao_perde_a_escolha(cena):
    deps, repo, _, _, enviar = cena
    repo.arquivos["_radar/2027-01-05.json"] = arquivo()
    fluxo.executar(deps, enviar)
    repo.fora_do_ar = True
    assert "✅ 1." in processar_botao("rq:2027-01-05:curso-sql-1", deps).texto
    assert radar.caminho_escolhas(DIA) not in repo.arquivos
    repo.fora_do_ar = False
    assert fluxo.executar(deps, enviar)["exportadas"] == 1
    assert repo.escolhas() == {"curso-sql-1": "quero"}
    assert fluxo.executar(deps, enviar)["exportadas"] == 0


@com_banco
def test_falha_no_telegram_libera_para_tentar_de_novo(cena):
    deps, repo, _, enviadas, enviar = cena
    repo.arquivos["_radar/2027-01-05.json"] = arquivo()

    def quebra(*a):
        raise RuntimeError("telegram fora")
    with pytest.raises(RuntimeError):
        fluxo.executar(deps, quebra)
    assert fluxo.executar(deps, enviar)["enviados"] == 1 and len(enviadas) == 1


@com_banco
def test_botoes_antigos_ou_estranhos(cena):
    deps, *_ = cena
    assert "não há nenhum radar" in processar_texto("/radar", deps).texto
    assert "não está mais" in processar_botao("rq:2027-01-05:sumiu", deps).texto
    assert processar_botao("rq:data-ruim:x", deps).texto == "Botão desconhecido."
    with psycopg.connect(URL_TESTE) as conexao:
        assert conexao.execute("SELECT COUNT(*) FROM radar_escolhas").fetchone()[0] == 0
