"""Testes offline das correções da versão 0.1.2: avisos de cópia vencida, SIDRA, cache, prazos e agregação."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from brasil_macro import http
from brasil_macro.ferramentas._comum import ferramenta
from brasil_macro.fontes import comexstat as cx
from brasil_macro.fontes.ibge import valor_sidra
from brasil_macro.transformacoes import periodos_incompletos

_CLIENTE_REAL = httpx.AsyncClient


def _servidor_falso(monkeypatch, respostas, atraso: float = 0.0):
    """Troca o transporte do httpx por um que devolve `respostas` em sequência."""
    chamadas: list[str] = []

    async def tratador(request: httpx.Request) -> httpx.Response:
        chamadas.append(str(request.url))
        if atraso:
            await asyncio.sleep(atraso)
        item = respostas[min(len(chamadas) - 1, len(respostas) - 1)]
        return httpx.Response(**item)

    def cliente(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(tratador)
        return _CLIENTE_REAL(*args, **kwargs)

    monkeypatch.setattr(http.httpx, "AsyncClient", cliente)
    return chamadas


class _ServidorFalso:
    """Imita o registro de ferramentas do SDK, guardando as funções registradas."""

    def __init__(self) -> None:
        self.ferramentas: dict = {}

    def tool(self, **_opcoes):
        def registrar(funcao):
            self.ferramentas[funcao.__name__] = funcao
            return funcao

        return registrar


# ------------------------------------------------------------- SIDRA


@pytest.mark.parametrize(
    "bruto, esperado",
    [("-", 0.0), (" - ", 0.0), ("0", 0.0), ("1.25", 1.25), ("...", None), ("..", None), ("X", None), (None, None)],
)
def test_valor_sidra_segue_sinais_convencionais_do_ibge(bruto, esperado):
    assert valor_sidra(bruto) == esperado


# ------------------------------------------------- cópia vencida do cache


def _preparar_copia_vencida(monkeypatch, rodar, url):
    _servidor_falso(monkeypatch, [{"status_code": 200, "json": {"valor": 1}}])

    async def preparar():
        await http.requisitar(url, ttl=60)
        await http.fechar()

    rodar(preparar())
    con = http._cache._conexao()
    con.execute("UPDATE respostas SET expira_em = ?", (time.time() - 60,))
    con.commit()
    _servidor_falso(monkeypatch, [{"status_code": 503}])


def test_ferramenta_avisa_quando_usa_copia_vencida(monkeypatch, rodar):
    url = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.432/dados"
    _preparar_copia_vencida(monkeypatch, rodar, url)
    servidor = _ServidorFalso()

    @ferramenta(servidor)
    async def consulta() -> dict:
        r = await http.requisitar(url, ttl=60, tentativas=1)
        return {"valor": r.json()["valor"]}

    async def chamar():
        try:
            return await servidor.ferramentas["consulta"]()
        finally:
            await http.fechar()

    saida = json.loads(rodar(chamar()).content[0].text)
    assert saida["valor"] == 1
    assert "api.bcb.gov.br" in saida["aviso_fonte_fora_do_ar"]


def test_aviso_de_copia_vencida_sobe_de_tarefas_paralelas(monkeypatch, rodar):
    url = "https://apisidra.ibge.gov.br/values/t/1"
    _preparar_copia_vencida(monkeypatch, rodar, url)
    servidor = _ServidorFalso()

    @ferramenta(servidor)
    async def painel_falso() -> dict:
        respostas = await asyncio.gather(http.requisitar(url, ttl=60, tentativas=1))
        return {"n": len(respostas)}

    async def chamar():
        try:
            return await servidor.ferramentas["painel_falso"]()
        finally:
            await http.fechar()

    saida = json.loads(rodar(chamar()).content[0].text)
    assert "apisidra.ibge.gov.br" in saida["aviso_fonte_fora_do_ar"]


def test_resposta_normal_nao_traz_aviso(monkeypatch, rodar):
    _servidor_falso(monkeypatch, [{"status_code": 200, "json": {"valor": 2}}])
    servidor = _ServidorFalso()

    @ferramenta(servidor)
    async def consulta() -> dict:
        r = await http.requisitar("https://exemplo.gov.br/ok", ttl=60)
        return r.json()

    async def chamar():
        try:
            return await servidor.ferramentas["consulta"]()
        finally:
            await http.fechar()

    assert json.loads(rodar(chamar()).content[0].text) == {"valor": 2}


# ------------------------------------------------- requisições simultâneas


def test_pedidos_iguais_simultaneos_compartilham_uma_ida_a_rede(monkeypatch, rodar):
    chamadas = _servidor_falso(monkeypatch, [{"status_code": 200, "json": [1]}], atraso=0.01)

    async def fluxo():
        try:
            return await asyncio.gather(*(http.requisitar("https://exemplo.gov.br/igual", ttl=0) for _ in range(3)))
        finally:
            await http.fechar()

    respostas = rodar(fluxo())
    assert len(chamadas) == 1
    assert all(r.json() == [1] for r in respostas)


def test_cancelar_quem_pediu_nao_interrompe_a_ida_a_rede(monkeypatch, rodar):
    chamadas = _servidor_falso(monkeypatch, [{"status_code": 200, "json": [7]}], atraso=0.05)
    url = "https://exemplo.gov.br/lento"

    async def fluxo():
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(http.requisitar(url, ttl=60), 0.001)
            # A ida à rede segue viva depois do cancelamento; o novo pedido a reaproveita (ou lê o cache).
            return await http.requisitar(url, ttl=60)
        finally:
            await http.fechar()

    r = rodar(fluxo())
    assert r.json() == [7]
    assert len(chamadas) == 1  # sem a tarefa própria, o cancelamento obrigaria a uma segunda ida à rede


# --------------------------------------------------------------- cache


def test_cache_poda_vencidas_antigas_e_respeita_o_teto(monkeypatch):
    monkeypatch.setenv("BRASIL_MACRO_CACHE_MAX_MB", "1")
    cache = http._Cache()
    um_terco_de_mb = b"x" * (350 * 1024)
    for i in range(5):
        cache.gravar(f"k{i}", f"https://exemplo.gov.br/{i}", um_terco_de_mb, ttl=3600)
    con = cache._conexao()
    # Ordem de chegada explícita: k0 é a mais antiga, k4 a mais nova.
    con.execute("UPDATE respostas SET obtido_em = ? + CAST(SUBSTR(chave, 2) AS REAL)", (time.time() - 100,))
    # A resposta k0 venceu há mais tempo do que a retenção permite.
    con.execute("UPDATE respostas SET expira_em = ? WHERE chave = 'k0'", (time.time() - http.RETENCAO_VENCIDAS - 1,))
    con.commit()

    removidas = cache.podar()

    restantes = [c for (c,) in con.execute("SELECT chave FROM respostas ORDER BY chave")]
    total = con.execute("SELECT SUM(LENGTH(corpo)) FROM respostas").fetchone()[0]
    assert removidas >= 2
    assert "k0" not in restantes
    assert "k4" in restantes  # as mais novas ficam
    assert total <= 1024 * 1024


def test_cache_guarda_vencidas_recentes_como_reserva(monkeypatch):
    cache = http._Cache()
    cache.gravar("k", "https://exemplo.gov.br/k", b"{}", ttl=3600)
    con = cache._conexao()
    con.execute("UPDATE respostas SET expira_em = ?", (time.time() - 3600,))
    con.commit()
    assert cache.podar() == 0
    assert cache.ler("k") is not None


# ------------------------------------------------------- ComexStat


def test_totais_recorrem_ao_ipeadata_quando_a_api_estoura_o_prazo(rodar, monkeypatch):
    async def lenta(*a, **kw):
        await asyncio.sleep(10)

    async def ultimo():
        return date(2026, 3, 1)

    async def ipea(fluxo):
        base = {"export": 100.0, "import": 60.0}[fluxo]
        return {date(2026, 1, 1): base}, "https://ipea/x", datetime(2026, 11, 1, tzinfo=timezone.utc), False

    monkeypatch.setattr(cx, "PRAZO_API_TOTAIS", 0.05)
    monkeypatch.setattr(cx, "consultar_periodo", lenta)
    monkeypatch.setattr(cx, "ultimo_mes_disponivel", ultimo)
    monkeypatch.setattr(cx, "_totais_ipea", ipea)

    async def fluxo():
        inicio = time.monotonic()
        serie = await cx.serie_totais("saldo")
        return serie, time.monotonic() - inicio, len(cx._tarefas)

    serie, duracao, em_segundo_plano = rodar(fluxo())
    assert duracao < 2
    assert serie.observacoes == [(date(2026, 1, 1), 40.0)]
    assert "Ipeadata" in serie.fonte
    assert any("segundo plano" in n for n in serie.notas)
    assert em_segundo_plano == 1  # a consulta oficial continua, para aquecer o cache


# --------------------------------------------------- períodos incompletos


def test_mes_corrente_de_serie_diaria_e_incompleto():
    hoje = date(2026, 12, 15)
    obs = [(date(2026, 11, d), 1.0) for d in range(1, 31)] + [(date(2026, 12, d), 1.0) for d in range(1, 16)]
    assert periodos_incompletos(obs, "diaria", "mensal", hoje) == {date(2026, 12, 1)}


def test_mes_encerrado_com_dados_ate_o_fim_e_completo():
    hoje = date(2026, 12, 15)
    obs = [(date(2026, 10, d), 1.0) for d in range(1, 30)]  # dados até 29/10 (31/10 cai num sábado)
    assert periodos_incompletos(obs, "diaria", "mensal", hoje) == set()


def test_trimestre_com_dois_meses_e_incompleto():
    obs = [(date(2026, m, 1), 1.0) for m in (7, 8, 9, 10, 11)]
    assert periodos_incompletos(obs, "mensal", "trimestral", date(2026, 12, 15)) == {date(2026, 10, 1)}


def test_mesma_periodicidade_nao_tem_periodo_incompleto():
    assert periodos_incompletos([(date(2026, 1, 1), 1.0)], "mensal", "mensal") == set()


def test_comparar_series_omite_periodo_parcial_na_soma(monkeypatch, rodar):
    from brasil_macro import catalogo
    from brasil_macro.ferramentas import series as ferramentas_series
    from brasil_macro.modelos import Serie, deslocar_meses

    hoje = date.today()
    inicio_mes = hoje.replace(day=1)
    # Diária até o primeiro dia do mês corrente (mês parcial); mensal até o mês anterior.
    diaria = sorted([(inicio_mes - timedelta(days=i), 1.0) for i in range(1, 400)] + [(inicio_mes, 1.0)])
    mensal = sorted((deslocar_meses(inicio_mes, -i), 0.5) for i in range(1, 14))

    async def falso(ind, inicio, fim):
        obs = diaria if ind.periodicidade == "diaria" else mensal
        obs = [(d, v) for d, v in obs if (inicio is None or d >= inicio)]
        return Serie(ind.nome, "teste", ind.id, "", ind.periodicidade, obs)

    monkeypatch.setattr(catalogo, "obter_dados", falso)
    servidor = _ServidorFalso()
    ferramentas_series.registrar(servidor)
    diario = next(i.id for i in catalogo.todos() if i.periodicidade == "diaria")
    mensal = next(i.id for i in catalogo.todos() if i.periodicidade == "mensal")

    resultado = rodar(
        servidor.ferramentas["comparar_series"]([diario, mensal], agregacao="soma", ultimos=3)
    )
    saida = json.loads(resultado.content[0].text)
    periodo_atual = f"{hoje.year}-{hoje.month:02d}"
    linha_atual = next((l for l in saida["linhas"] if l[0] == periodo_atual), None)
    assert linha_atual is None or linha_atual[1] is None
    assert any("incompleto" in n for n in saida["notas"])


def test_fonte_alternativa_do_buscador_nao_e_sobrescrita(monkeypatch, rodar):
    from brasil_macro import catalogo
    from brasil_macro.modelos import Serie

    ind = catalogo.obter_indicador("saldo_comercial")

    async def com_fallback(tipo, inicio, fim):
        return Serie("x", "MDIC/Secex via IPEA/Ipeadata", "COMEX saldo", "", "mensal", [])

    async def normal(tipo, inicio, fim):
        return Serie("x", cx.ROTULO, "COMEX saldo", "", "mensal", [])

    monkeypatch.setattr(cx, "serie_totais", com_fallback)
    assert "Ipeadata" in rodar(catalogo.obter_dados(ind)).fonte
    monkeypatch.setattr(cx, "serie_totais", normal)
    assert rodar(catalogo.obter_dados(ind)).fonte == catalogo.rotulo_fonte(ind)


# ------------------------------------------------------------- fonte que não aceita conexão


@pytest.mark.parametrize(
    "erro, esperadas",
    [(httpx.ConnectError, 2), (httpx.ConnectTimeout, 2), (httpx.ReadTimeout, 4)],
)
def test_falha_de_conexao_desiste_antes(monkeypatch, rodar, erro, esperadas):
    chamadas: list[float] = []

    async def tratador(request: httpx.Request) -> httpx.Response:
        chamadas.append(request.extensions["timeout"]["connect"])
        raise erro("fora do ar", request=request)

    def cliente(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(tratador)
        return _CLIENTE_REAL(*args, **kwargs)

    async def sem_espera(_segundos):
        return None

    monkeypatch.setattr(http.httpx, "AsyncClient", cliente)
    monkeypatch.setattr(http.asyncio, "sleep", sem_espera)
    with pytest.raises(http.ErroFonte, match=f"após {esperadas} tentativas"):
        rodar(http.requisitar("https://exemplo.gov.br/dados", ttl=0, tempo_limite=180))
    assert chamadas == [http.TEMPO_CONEXAO] * esperadas
