"""Acesso HTTP compartilhado por todas as fontes.

Concentra o que as APIs oficiais exigem na prática: cache em disco, novas
tentativas, limite de concorrência por host e reaproveitamento de uma resposta
antiga quando a fonte está fora do ar.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx

from . import __version__

AGENTE = f"mcp-brasil-macro/{__version__}"

TTL_CURTO = 15 * 60  # séries diárias, expectativas, calendário
TTL_HORA = 3600  # arquivos grandes atualizados uma vez por dia
TTL_MEDIO = 6 * 3600  # séries mensais e trimestrais
TTL_LONGO = 7 * 24 * 3600  # metadados, que quase nunca mudam

# Respostas vencidas continuam no cache por este tempo, para servir de reserva se a fonte cair.
RETENCAO_VENCIDAS = 30 * 24 * 3600
TAMANHO_MAXIMO_PADRAO_MB = 1024  # teto do cache em disco; BRASIL_MACRO_CACHE_MAX_MB muda

_REPETIVEIS = {429, 500, 502, 503, 504}

# Fonte que não aceita conexão raramente volta em segundos: prazo e tentativas menores
# que os de uma resposta lenta, para quem consulta não esperar minutos por um erro.
TEMPO_CONEXAO = 10.0
TENTATIVAS_CONEXAO = 2


class ErroFonte(RuntimeError):
    """Falha ao consultar uma fonte oficial; a mensagem já está pronta para o usuário."""


@dataclass(frozen=True)
class _Politica:
    concorrencia: int = 4
    intervalo: float = 0.0  # segundos mínimos entre requisições ao mesmo host


# Limites observados em teste: o IBGE devolve corpo vazio sob chamadas paralelas
# e o ComexStat responde 429 pedindo 10 segundos entre requisições.
_POLITICAS: dict[str, _Politica] = {
    "servicodados.ibge.gov.br": _Politica(1, 0.25),
    "apisidra.ibge.gov.br": _Politica(2, 0.1),
    "api-comexstat.mdic.gov.br": _Politica(1, 20.0),
}
_PADRAO = _Politica()


@dataclass
class Resposta:
    corpo: bytes
    url: str
    status: int
    consultado_em: datetime
    do_cache: bool = False
    desatualizado: bool = False  # a fonte falhou e isto é uma cópia vencida do cache

    def texto(self, codificacao: str = "utf-8") -> str:
        return self.corpo.decode(codificacao, "replace")

    def json(self) -> Any:
        return json.loads(self.corpo.decode("utf-8-sig", "replace"))


# --------------------------------------------------------------------- cache


def _dir_cache() -> Path:
    definido = os.environ.get("BRASIL_MACRO_CACHE_DIR")
    if definido:
        return Path(definido)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "mcp-brasil-macro" / "cache"
    return Path.home() / ".cache" / "mcp-brasil-macro"


def _teto_bytes() -> int:
    bruto = os.environ.get("BRASIL_MACRO_CACHE_MAX_MB", "").strip()
    try:
        mb = float(bruto) if bruto else TAMANHO_MAXIMO_PADRAO_MB
    except ValueError:
        mb = TAMANHO_MAXIMO_PADRAO_MB
    return int(max(mb, 1) * 1024 * 1024)


# Depois de gravar tantos bytes, o cache confere o próprio tamanho de novo.
_PODAR_A_CADA_BYTES = 64 * 1024 * 1024


class _Cache:
    """Cache de respostas em SQLite. Se o disco falhar, o servidor segue sem cache.

    Fontes como CVM, ANP e Tesouro Direto entregam arquivos de 10 MB ou mais, então o cache
    se poda: apaga respostas vencidas há mais de RETENCAO_VENCIDAS e, acima do teto de
    tamanho, as mais antigas.
    """

    def __init__(self) -> None:
        self._trava = threading.Lock()
        self._con: sqlite3.Connection | None = None
        self._pasta: Path | None = None
        self._indisponivel = False
        self._gravados_desde_poda = 0

    def _conexao(self) -> sqlite3.Connection | None:
        pasta = _dir_cache()
        if self._con is not None and pasta == self._pasta:
            return self._con
        if self._indisponivel and pasta == self._pasta:
            return None
        self._pasta = pasta
        try:
            pasta.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(pasta / "respostas.sqlite", check_same_thread=False, timeout=30)
            # Só vale para bancos novos (ou depois de um VACUUM): deixa devolver ao disco o espaço podado.
            con.execute("PRAGMA auto_vacuum=INCREMENTAL")
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(
                "CREATE TABLE IF NOT EXISTS respostas ("
                "chave TEXT PRIMARY KEY, url TEXT NOT NULL, obtido_em REAL NOT NULL, "
                "expira_em REAL NOT NULL, corpo BLOB NOT NULL)"
            )
            con.commit()
        except (sqlite3.Error, OSError) as erro:
            print(f"[brasil-macro] cache desativado: {erro}", file=sys.stderr)
            self._con = None
            self._indisponivel = True
            return None
        self._con = con
        self._indisponivel = False
        self._podar(con, compactar=True)
        return con

    def _podar(self, con: sqlite3.Connection, *, compactar: bool = False) -> int:
        """Apaga o que passou da retenção e, acima do teto, as respostas mais antigas.

        Devolve quantas foram removidas. Chamado com a trava já tomada (ou na abertura).
        """
        self._gravados_desde_poda = 0
        try:
            removidas = con.execute(
                "DELETE FROM respostas WHERE expira_em < ?", (time.time() - RETENCAO_VENCIDAS,)
            ).rowcount
            teto = _teto_bytes()
            total = con.execute("SELECT COALESCE(SUM(LENGTH(corpo)), 0) FROM respostas").fetchone()[0]
            if total > teto:
                alvo = teto * 0.8  # folga, para não podar a cada gravação
                antigas = con.execute("SELECT chave, LENGTH(corpo) FROM respostas ORDER BY obtido_em").fetchall()
                for chave, tamanho in antigas:
                    if total <= alvo:
                        break
                    con.execute("DELETE FROM respostas WHERE chave = ?", (chave,))
                    total -= tamanho
                    removidas += 1
            con.commit()
            if removidas:
                modo = con.execute("PRAGMA auto_vacuum").fetchone()[0]
                if modo == 2:  # INCREMENTAL
                    con.execute("PRAGMA incremental_vacuum")
                elif compactar:
                    # Banco criado por versão anterior, sem auto_vacuum: um VACUUM devolve o espaço
                    # e passa a valer o modo incremental. Só na abertura, para não travar consultas.
                    con.execute("VACUUM")
            return removidas
        except sqlite3.Error as erro:
            print(f"[brasil-macro] falha ao podar o cache: {erro}", file=sys.stderr)
            return 0

    def ler(self, chave: str) -> tuple[bytes, float, float] | None:
        with self._trava:
            con = self._conexao()
            if con is None:
                return None
            try:
                linha = con.execute(
                    "SELECT corpo, obtido_em, expira_em FROM respostas WHERE chave = ?", (chave,)
                ).fetchone()
            except sqlite3.Error:
                return None
        return (bytes(linha[0]), linha[1], linha[2]) if linha else None

    def gravar(self, chave: str, url: str, corpo: bytes, ttl: float) -> None:
        agora = time.time()
        with self._trava:
            con = self._conexao()
            if con is None:
                return
            try:
                con.execute(
                    "INSERT OR REPLACE INTO respostas (chave, url, obtido_em, expira_em, corpo) VALUES (?, ?, ?, ?, ?)",
                    (chave, url, agora, agora + ttl, corpo),
                )
                con.commit()
            except sqlite3.Error as erro:
                print(f"[brasil-macro] falha ao gravar no cache: {erro}", file=sys.stderr)
                return
            self._gravados_desde_poda += len(corpo)
            if self._gravados_desde_poda >= _PODAR_A_CADA_BYTES:
                self._podar(con)

    def podar(self) -> int:
        """Poda o cache agora; devolve quantas respostas foram removidas."""
        with self._trava:
            con = self._conexao()
            return 0 if con is None else self._podar(con)

    def limpar(self) -> int:
        with self._trava:
            con = self._conexao()
            if con is None:
                return 0
            try:
                n = con.execute("DELETE FROM respostas").rowcount
                con.commit()
                return n
            except sqlite3.Error:
                return 0


_cache = _Cache()


def limpar_cache() -> int:
    """Apaga todas as respostas guardadas; devolve quantas foram removidas."""
    return _cache.limpar()


# ---------------------------------------------------- avisos de cópia vencida

# Lista mutável posta no contexto por quem quer saber se alguma resposta veio de cópia vencida.
# As tarefas criadas com asyncio.gather herdam a mesma lista, então os avisos sobem até a ferramenta.
_vencidas: ContextVar[list[str] | None] = ContextVar("brasil_macro_vencidas", default=None)


@contextlib.contextmanager
def monitorar_copias_vencidas() -> Iterator[list[str]]:
    """Junta os hosts que responderam com cópia vencida do cache durante o bloco."""
    lista: list[str] = []
    token = _vencidas.set(lista)
    try:
        yield lista
    finally:
        _vencidas.reset(token)


def _anotar_vencida(url: str) -> None:
    lista = _vencidas.get()
    host = urlsplit(url).hostname or url
    if lista is not None and host not in lista:
        lista.append(host)


# ------------------------------------------------------------------- sessão


class _Sessao:
    """Estado preso a um laço de eventos: cliente HTTP, semáforos, relógios e consultas em andamento."""

    def __init__(self) -> None:
        self.cliente = httpx.AsyncClient(
            headers={"User-Agent": AGENTE, "Accept": "application/json, text/plain, */*"},
            follow_redirects=True,
        )
        self.semaforos: dict[str, asyncio.Semaphore] = {}
        self.ultimo: dict[str, float] = {}
        self.em_andamento: dict[str, asyncio.Task[Resposta]] = {}


_sessao: _Sessao | None = None
_laco: asyncio.AbstractEventLoop | None = None


def _sessao_atual() -> _Sessao:
    global _sessao, _laco
    laco = asyncio.get_running_loop()
    if _sessao is None or laco is not _laco:
        _sessao = _Sessao()
        _laco = laco
    return _sessao


async def fechar() -> None:
    global _sessao, _laco
    if _sessao is not None and _laco is asyncio.get_running_loop():
        for tarefa in list(_sessao.em_andamento.values()):
            tarefa.cancel()
        await _sessao.cliente.aclose()
    _sessao = None
    _laco = None


# --------------------------------------------------------------- requisição


def _chave(metodo: str, url: str, json_corpo: Any, corpo: bytes | str | None) -> str:
    partes = [metodo.upper(), url]
    partes.append(json.dumps(json_corpo, sort_keys=True, ensure_ascii=False) if json_corpo is not None else "")
    if isinstance(corpo, bytes):
        partes.append(corpo.decode("utf-8", "replace"))
    else:
        partes.append(corpo or "")
    return hashlib.sha256("\x1f".join(partes).encode("utf-8")).hexdigest()


def _json_valido(corpo: bytes) -> bool:
    try:
        json.loads(corpo.decode("utf-8-sig", "replace"))
        return True
    except ValueError:
        return False


async def requisitar(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    metodo: str = "GET",
    json_corpo: Any = None,
    corpo: bytes | str | None = None,
    cabecalhos: dict[str, str] | None = None,
    ttl: float = TTL_MEDIO,
    tempo_limite: float = 60.0,
    tentativas: int = 4,
    aceitar: tuple[int, ...] = (200,),
    espera_json: bool = False,
) -> Resposta:
    """Faz uma requisição a uma fonte oficial, com cache e novas tentativas.

    `aceitar` lista os status devolvidos ao chamador sem erro (algumas APIs usam
    404 para "sem dados no período"). Só respostas 200 entram no cache.
    Com `espera_json`, um corpo que não é JSON conta como falha passageira.

    Pedidos iguais feitos ao mesmo tempo compartilham uma única ida à rede. A ida à
    rede roda numa tarefa própria: se quem pediu for cancelado (por um prazo, por
    exemplo), ela termina mesmo assim e deixa a resposta no cache para a próxima vez.
    """
    url_completa = str(httpx.URL(url, params=params)) if params else url
    chave = _chave(metodo, url_completa, json_corpo, corpo)
    usar_cache = ttl > 0 and not os.environ.get("BRASIL_MACRO_SEM_CACHE")

    guardado = await asyncio.to_thread(_cache.ler, chave) if usar_cache else None
    if guardado and guardado[2] > time.time():
        return Resposta(
            corpo=guardado[0],
            url=url_completa,
            status=200,
            consultado_em=datetime.fromtimestamp(guardado[1], timezone.utc),
            do_cache=True,
        )

    sessao = _sessao_atual()
    tarefa = sessao.em_andamento.get(chave)
    if tarefa is None:
        tarefa = asyncio.ensure_future(
            _ir_a_rede(
                sessao,
                url_completa,
                chave,
                guardado,
                usar_cache=usar_cache,
                metodo=metodo,
                json_corpo=json_corpo,
                corpo=corpo,
                cabecalhos=cabecalhos,
                ttl=ttl,
                tempo_limite=tempo_limite,
                tentativas=tentativas,
                aceitar=aceitar,
                espera_json=espera_json,
            )
        )
        sessao.em_andamento[chave] = tarefa
        tarefa.add_done_callback(lambda t: _encerrar(sessao, chave, t))
    resposta = await asyncio.shield(tarefa)
    if resposta.desatualizado:
        _anotar_vencida(resposta.url)
    return resposta


def _encerrar(sessao: _Sessao, chave: str, tarefa: asyncio.Task[Resposta]) -> None:
    if sessao.em_andamento.get(chave) is tarefa:
        del sessao.em_andamento[chave]
    if not tarefa.cancelled():
        tarefa.exception()  # marca a exceção como lida quando ninguém mais espera a tarefa


async def _ir_a_rede(
    sessao: _Sessao,
    url_completa: str,
    chave: str,
    guardado: tuple[bytes, float, float] | None,
    *,
    usar_cache: bool,
    metodo: str,
    json_corpo: Any,
    corpo: bytes | str | None,
    cabecalhos: dict[str, str] | None,
    ttl: float,
    tempo_limite: float,
    tentativas: int,
    aceitar: tuple[int, ...],
    espera_json: bool,
) -> Resposta:
    host = urlsplit(url_completa).hostname or ""
    politica = _POLITICAS.get(host, _PADRAO)
    semaforo = sessao.semaforos.setdefault(host, asyncio.Semaphore(politica.concorrencia))
    extras = dict(cabecalhos or {})
    ultimo_erro = "sem resposta"
    falhas_conexao = 0

    for tentativa in range(1, tentativas + 1):
        espera = min(2.0 ** (tentativa - 1), 8.0)
        try:
            async with semaforo:
                if politica.intervalo:
                    falta = sessao.ultimo.get(host, 0.0) + politica.intervalo - time.monotonic()
                    if falta > 0:
                        await asyncio.sleep(falta)
                try:
                    r = await sessao.cliente.request(
                        metodo,
                        url_completa,
                        json=json_corpo,
                        content=corpo,
                        headers=extras or None,
                        timeout=httpx.Timeout(tempo_limite, connect=min(TEMPO_CONEXAO, tempo_limite)),
                    )
                finally:
                    sessao.ultimo[host] = time.monotonic()
        except httpx.HTTPError as erro:
            ultimo_erro = f"{type(erro).__name__}: {erro}".rstrip(": ")
            if isinstance(erro, (httpx.ConnectError, httpx.ConnectTimeout)):
                falhas_conexao += 1
                if falhas_conexao >= TENTATIVAS_CONEXAO:
                    break
        else:
            if r.status_code == 304:
                # A API do BCB às vezes devolve 304 sem corpo a quem não mandou
                # cabeçalho condicional; pedir sem cache contorna.
                extras.update({"Cache-Control": "no-cache", "Pragma": "no-cache"})
                ultimo_erro = "HTTP 304 sem conteúdo"
                espera = 0.3
            elif r.status_code in aceitar:
                dados = r.content
                if r.status_code == 200 and espera_json and not _json_valido(dados):
                    ultimo_erro = "resposta vazia ou fora do formato JSON"
                else:
                    if usar_cache and r.status_code == 200:
                        await asyncio.to_thread(_cache.gravar, chave, url_completa, dados, ttl)
                    return Resposta(dados, url_completa, r.status_code, datetime.now(timezone.utc))
            elif r.status_code in _REPETIVEIS:
                ultimo_erro = f"HTTP {r.status_code}"
                if r.status_code == 429:
                    pedido = r.headers.get("Retry-After", "")
                    espera = max(espera, politica.intervalo, float(pedido) if pedido.isdigit() else 5.0)
            else:
                trecho = r.text[:300].strip().replace("\n", " ")
                raise ErroFonte(f"{host} respondeu HTTP {r.status_code} para {url_completa}. Resposta: {trecho}")
        if tentativa < tentativas:
            await asyncio.sleep(espera)

    if guardado:
        return Resposta(
            corpo=guardado[0],
            url=url_completa,
            status=200,
            consultado_em=datetime.fromtimestamp(guardado[1], timezone.utc),
            do_cache=True,
            desatualizado=True,
        )
    raise ErroFonte(
        f"Não foi possível consultar {host} após {tentativa} tentativas ({ultimo_erro}). URL: {url_completa}"
    )
