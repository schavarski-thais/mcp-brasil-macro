# Changelog

## Não publicado

### Correções

- **Indicadores que devolviam outro dado.**
  - `multiplicador_monetario` devolvia um componente do cálculo (SGS 7530, cerca de 0,53); agora usa o multiplicador (SGS 7534, cerca de 1,47).
  - `pessoal_ocupado_total` devolvia o emprego formal na agropecuária (SGS 28785), rotulado como indústria e em milhões. Saiu; no lugar entra `emprego_formal_industria_transformacao` (SGS 28787, vínculos, com ajuste sazonal).
  - `divida_liquida_governo_federal_pib` devolvia só a parte do Banco Central (SGS 4505, cerca de -0,9% do PIB). Saiu; o indicador certo é `dlsp_governo_federal_bc_pib` (SGS 4503), que passa a responder pelos mesmos apelidos.
  - `credito_juros_financiamento_imobiliario_pf` (SGS 20772) agora diz no nome que são as taxas de mercado, e os apelidos genéricos passaram para o total (`credito_juros_pf_imobiliario`).
- **Fonte fora do ar falha em segundos.** A conexão tem 10 s de prazo e 2 tentativas; antes eram 60 s ou mais e 4 tentativas, cerca de 4 min por consulta. Respostas lentas mantêm o prazo anterior.
- **Ipeadata por HTTPS**, sem passar pelo redirecionamento.

### Projeto

- O validador do catálogo compara o nome oficial de cada série com o registrado em `scripts/nomes_sgs.json`, e o job semanal reprova quando divergem.
- O job semanal repete em 1 h os testes de rede que falharam e só reprova se a falha continuar.
- Transferegov, CVM e BNDES são testados separadamente.
- Se o BNDES não aceitar conexão, o teste dele é pulado com um aviso em vez de reprovar o job.
- `conferir_sidra.py` deixa de marcar o PIB anual como série parada.
- `actions/checkout` e `actions/setup-python` atualizadas para a v7.

## 0.1.2

### Correções

- **SIDRA:** o sinal `-` passa a valer 0. Na convenção do IBGE ele é zero absoluto; antes virava valor ausente.
- **Aviso de fonte fora do ar em todas as fontes.** Quando a fonte cai e a resposta sai de uma cópia vencida do cache, a ferramenta traz o campo `aviso_fonte_fora_do_ar`. Antes, só ComexStat, Ipeadata e Tesouro avisavam; BCB/SGS, IBGE/SIDRA, ANP e CVM devolviam o dado antigo sem aviso.
- **ComexStat sem travar o painel.** Com o cache frio, `painel(tema="geral")` levava cerca de 150 s, por causa dos 20 s exigidos entre chamadas ao ComexStat, e estourava o tempo limite dos clientes MCP. Agora os totais de comércio exterior dão 25 s à API oficial; se ela não responder nesse prazo, a resposta usa o Ipeadata e a consulta oficial termina em segundo plano. O painel frio caiu para cerca de 27 s.
- **Rótulo da fonte no fallback.** A coluna `fonte` mostra "MDIC/Secex via IPEA/Ipeadata" quando os dados vêm do Ipeadata. Antes, o catálogo sobrescrevia o rótulo com "ComexStat".
- **`comparar_series` com períodos incompletos.** Ao agregar com `soma` ou `media`, o período ainda em curso (ou com meses faltando) é omitido, porque não se compara aos demais. Com `ultimo`, ele fica e vem com uma nota. Com `transformacao`, cada série agora é buscada uma vez só.
- **Descrições das ferramentas sem indentação.** Antes do Python 3.13, as docstrings mantinham a indentação do código, e esses espaços iam no contexto do modelo em cada descrição.
- **Versão única.** O servidor anuncia a versão do pacote (antes dizia 0.1.0) e o User-Agent usa a mesma.

### Desempenho e recursos

- Leitura dos arquivos grandes da CVM (cadastro e informe diário) e da ANP fora do laço de eventos: o servidor continua respondendo enquanto processa.
- O cadastro da CVM é montado uma vez por versão do arquivo, e não a cada chamada.
- O cache SQLite se poda: apaga respostas vencidas há mais de 30 dias e respeita um teto de tamanho (`BRASIL_MACRO_CACHE_MAX_MB`, padrão 1024).
- Leituras e gravações do cache fora do laço de eventos.
- Pedidos iguais e simultâneos compartilham uma ida à rede. Se quem pediu for cancelado, a consulta termina mesmo assim e fica no cache.
- O CSV de 14 MB do Tesouro Direto fica 1 h em cache (antes eram 15 min).

### Projeto

- CI no GitHub Actions: testes offline em Python 3.11 a 3.13 a cada push e PR, e um job semanal com os testes de rede e as conferências do catálogo.
- Novos testes em `tests/test_correcoes.py`.
