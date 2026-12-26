# Escritório de Trade — Robô Binance Futuros

Robô que analisa os contratos perpétuos USDT da **Binance Futures USDⓈ-M**
e mostra as melhores oportunidades com score explicado por departamento.

## Onde ele roda (desenho atual)

O primeiro teste real rodando direto no **GitHub Actions** retornou
**Binance HTTP 451**: a Binance recusou o IP/localização do servidor do
GitHub. Sem VPN/proxy para burlar restrição, o desenho mudou:

- **Render (plano free)** foi o primeiro executor testado
  (`server.py` + `render.yaml` neste repositório). O Blueprint define
  **dois** serviços iguais, só muda a região:
  - `escritorio-trade-bot` em **Singapore**;
  - `escritorio-trade-bot-fra` em **Frankfurt**.
  Os dois receberam **Binance HTTP 418** (ver abaixo). O **Railway**
  foi pesquisado e **descartado**: a equipe do Railway confirma que
  a Binance bloqueia os IPs deles. O próximo teste é a **Vercel
  Hobby em Singapore (`sin1`)**, com **uma única requisição pública**
  de teste antes de comprometer o robô (seção "Teste na Vercel"
  abaixo). Render e Railway continuam configurados e não são
  removidos por esse teste.
- **GitHub Actions** só serve de despertador: a cada **5 minutos** ele
  chama `POST /run` no executor escolhido com um token secreto no
  header `X-Run-Token`. Quem fala com a Binance é o executor
  (Render ou Railway), nunca o GitHub.

### O que aconteceu no primeiro teste real (25/12/2026)

O serviço de Singapore subiu (**Live**, plano **Free**), o GitHub
acordou ele (workflow verde), mas o primeiro scan retornou
**Binance HTTP 418**: o IP compartilhado do Render em Singapore já
estava temporariamente banido pela Binance por excesso de pedidos
(o limite é por IP, e o IP é dividido com outros usuários). Não foi
erro da conta nem do token, e nenhuma ordem foi enviada. O workflow
do GitHub foi **desativado** para não ficar chamando durante o ban.

Por isso o Blueprint ganhou o serviço de teste em **Frankfurt**
(`escritorio-trade-bot-fra`, também **Free**, trading desligado).
O teste manual de Frankfurt (25/12/2026) **também retornou Binance
HTTP 418**, com banimento até **2026-12-27T03:38:00Z**
(00:38 de 27/12 no horário de São Paulo); o backoff funcionou e o
workflow foi desativado de novo. Ou seja: os IPs compartilhados do
Render nas duas regiões estavam banidos. O executor seguinte,
**Vercel Hobby em Singapore (`sin1`)**, passou no teste único em
25/12/2026 às 21:27 (São Paulo): `{"ok": true, "status_http": 200}`.
Sem garantia permanente: o IP de lá também é compartilhado e pode
receber 418/451 depois. Sem VPN/proxy. (O Railway foi descartado: a
equipe deles confirma que a Binance bloqueia os IPs do Railway.)

### Backoff automático em HTTP 429/418

Se a Binance responder **429** (limite de pedidos) ou **418** (ban
temporário do IP), o robô:

- lê o header `Retry-After` e/ou o "banned until" da mensagem, quando
  a Binance informa; sem informação, espera um mínimo conservador
  (60s no 429, 15 min no 418);
- expõe só `retry_after_seconds` e `banned_until` no `/status` e nos
  logs — nunca IP, saldo, secret ou dados da conta;
- **recusa novos scans** até o prazo acabar: `POST /run` responde
  `429 {"error": "binance_backoff", ...}` e o `/status` mostra
  `state: "backoff"`, sem chamar a Binance de novo;
- guarda esse prazo **só na memória**: reinício ou novo deploy do
  executor zera o backoff (por isso o workflow fica desativado até o
  teste manual decidir o executor).
- `GET /health` responde só `{"status": "ok"}` e `GET /status` mostra
  apenas estado, horários e um resumo redigido do último scan — nunca
  saldo, secrets ou IDs de ordens.
- Nos planos free o serviço "dorme" após um tempo sem tráfego; a
  chamada do GitHub acorda o serviço (a primeira resposta pode
  demorar um pouco).

> **Trading começa DESLIGADO.** Sem a variável `TRADING_ENABLED` igual a
> exatamente `true`, o robô só analisa. Nenhuma ordem é enviada.
>
> **Sem promessa de lucro.** Trade com alavancagem pode perder dinheiro,
> inclusive rápido. O teste foi dimensionado para uma banca de 5 USDT.

## O que ele analisa

- Todos os contratos perpétuos USDT em negociação (triagem por liquidez,
  spread e movimento).
- Análise profunda multi-timeframe (**15m / 1h / 4h**) nos melhores candidatos:
  tendência (EMAs), momentum (RSI/MACD), volatilidade (ATR), volume,
  estrutura de preço (rompimento, pullback, suporte/resistência).
- Regime geral BTC/ETH e força relativa do ativo contra o BTC.
- Derivativos: funding, variação de open interest, long/short ratio e
  taker buy/sell nos candidatos principais.
- Liquidez, spread do book e custo estimado de taxas/slippage.
- Penalidades: ativo esticado da média, funding extremo, volatilidade
  anormal, baixa liquidez, spread alto e conflito entre timeframes.
- Score 0–100 por departamento: Tendência, Momentum, Estrutura,
  Volume/liquidez, Derivativos, Regime/força relativa e Custo/risco,
  com motivos e recusas nos logs/resumo da execução.

## Regras de risco do teste (travadas no código)

- Banca de teste: **5 USDT**; **uma posição por vez**; margem **isolada**.
- Stop loss e take profit obrigatórios, colocados logo após a entrada.
  Se a proteção falhar, o robô tenta fechar a posição na hora.
- Risco máximo estimado: **0,10 USDT** por operação comum.
- **BTCUSDT/ETHUSDT só com score excepcional** (mínimo 82) e risco máximo
  de **0,25 USDT**. Score mínimo comum: 72.
- Parada no dia ao perder **0,50 USDT** realizado (inclui taxas e funding).
- Alavancagem máxima: 5x comum, 10x ETH, 20x BTC — só o necessário para
  atingir o notional mínimo, sem usar a banca inteira como margem.
- Respeita os filtros reais da Binance (`minNotional`, `stepSize`,
  `tickSize`, `minQty`) e o saldo disponível. Se o risco mínimo não couber,
  a operação é recusada.
- Conta em Hedge Mode é recusada (use One-way Mode neste teste).

## Secrets necessários (nunca no código, nunca no chat)

Os secrets ficam no **painel do executor** (variáveis de ambiente do
serviço no Render ou no Railway), nunca neste repositório público.
No `render.yaml` eles estão marcados com `sync: false`, ou seja: o
Render pede os valores na criação do Blueprint e eles não são
gravados no GitHub. No Railway eles são cadastrados na aba
**Variables** do serviço, do mesmo jeito fora do código.

| Variável | O que é |
| --- | --- |
| `RUN_TOKEN` | Senha longa e aleatória que o GitHub usa para acordar o robô. O mesmo valor vai depois num secret do GitHub. Nunca mandar no chat. |
| `BINANCE_API_KEY` | API Key ID gerado pela Binance para a chave Ed25519 |
| `BINANCE_PRIVATE_KEY` | Chave privada Ed25519 em formato PEM (a pública vai na Binance) |
| `TRADING_ENABLED` | Começa `false`. Só vira `true` depois do teste de leitura confirmar saldo/posições e com decisão explícita do dono. |

Permissões da chave na Binance: **leitura + Futuros ligados**;
**saque e transferência desligados**.

## Deploy no Render (passo a passo)

1. Criar conta gratuita no Render e entrar no painel.
2. **New → Blueprint** e conectar este repositório
   (`escritorio-trade-bot`, branch `main`). O Render lê o `render.yaml`
   sozinho e cria os dois web services Python do plano **free**:
   Singapore (`escritorio-trade-bot`) e Frankfurt
   (`escritorio-trade-bot-fra`).
3. Quando ele pedir as variáveis `sync: false` de cada serviço:
   - `RUN_TOKEN`: usar **o mesmo valor** nos dois serviços (é o mesmo
     que está no secret do GitHub). Não mandar no chat.
   - `BINANCE_API_KEY` e `BINANCE_PRIVATE_KEY`: deixar **em branco**
     por enquanto — o robô só analisa, sem operar. Elas entram depois,
     na aba **Environment** do serviço que for escolhido.
4. Confirmar/Apply e esperar os deploys terminarem. Conferir antes de
   confirmar: os dois no plano **Free**, um em **Singapore** e o outro
   em **Frankfurt**, `TRADING_ENABLED=false` nos dois.
5. Abrir a URL de cada serviço + `/health` no navegador: tem que
   responder `{"status": "ok"}`. Depois abrir `/status`.

Se o Blueprint já existe (caso atual), basta abrir o Blueprint no
painel do Render e fazer **Manual sync**/Apply para ele criar o novo
serviço de Frankfurt a partir do `render.yaml` atualizado; o serviço
de Singapore não muda. Na sincronização, o Render pede as variáveis
`sync: false` do serviço novo: preencher o `RUN_TOKEN` com o mesmo
valor já usado e deixar os campos da Binance em branco.

## Deploy no Railway (descartado — mantido só como registro)

Singapore e Frankfurt no Render receberam HTTP 418. O Railway foi
preparado, mas a pesquisa concluiu que a Binance bloqueia os IPs
deles (confirmação da equipe do Railway), então **não usar**: o
teste atual é a Vercel `sin1` (seção abaixo). Esta seção fica só
como registro do que foi preparado. O repositório já está preparado:

- `Procfile` com `web: python server.py` (o Railpack do Railway
  detecta comandos de Procfile);
- `railpack.json` fixando o provider `python` e o start command
  `python server.py`;
- `server.py` já escuta em `0.0.0.0:$PORT`, como o Railway exige;
- `requirements.txt` já lista a única dependência (`cryptography`).

Não há `railway.toml`: o Railway depreciou esse arquivo para serviços
novos. Healthcheck e domínio público são configurados no painel.

### Passo a passo (pelo celular)

1. Abrir [railway.com](https://railway.com) e entrar com **Login with
   GitHub**, usando a mesma conta do repositório
   (`guilhermegrsousa10-tech`, que entra pelo Google). Entrar com o
   GitHub também é o que pode liberar o **Full Trial** (rede de saída
   completa); conta não verificada cai no Limited Trial, com saída
   restrita — se isso acontecer, parar e avisar antes de testar.
2. **New Project → Deploy from GitHub repo** e escolher
   `escritorio-trade-bot` (branch `main`). Se o Railway pedir
   autorização no GitHub, autorizar só esse repositório. O primeiro
   deploy pode começar sozinho; tudo bem, ele sobe com trading
   desligado e sem token (o `/run` fica fechado até o passo 4).
3. Abrir o serviço criado → **Settings** → região (**Region**):
   escolher **Southeast Asia (Singapore)**. Se Singapore não estiver
   disponível, **EU West (Amsterdam)**. A escolha de região vale
   durante o Trial; no plano Free depois do Trial quem escolhe a
   região é o Railway (ver custos abaixo).
4. Na aba **Variables** do serviço, cadastrar:
   - `RUN_TOKEN`: **o mesmo valor** já usado no Render e no secret do
     GitHub. Nunca mandar no chat.
   - `TRADING_ENABLED`: `false`.
   - `BINANCE_API_KEY` e `BINANCE_PRIVATE_KEY`: **não cadastrar**
     por enquanto (nem em branco) — o robô só analisa, sem operar.
5. Em **Settings → Networking** (Public Networking), tocar em
   **Generate Domain** para criar o endereço público
   `*.up.railway.app` do serviço.
6. Se o painel oferecer **Healthcheck Path** (em Settings, seção de
   deploy), preencher `/health`. Se não aparecer, sem problema: o
   teste manual do `/health` no passo seguinte cumpre o papel.
7. Esperar o deploy ficar **Active**/sucesso e abrir no navegador:
   `https://SEU-DOMINIO.up.railway.app/health` tem que responder
   `{"status": "ok"}`; depois abrir `/status` (deve mostrar
   `state: "idle"`, sem scan ainda).
8. **Não religar o workflow do GitHub ainda.** O teste é um scan
   manual único (ver seção seguinte), com o workflow desativado.

### Custos e limites do Railway (conferir na hora)

- Conta nova entra no **Trial**: crédito único de **US$ 5 por 30
  dias**, **sem cartão**. Durante o Trial o serviço não dorme e dá
  para escolher a região.
- Acabando o Trial (30 dias ou crédito gasto), a conta cai no plano
  **Free**, também sem cartão. Na documentação oficial consultada em
  26/12/2026, o Free inclui **US$ 5 de uso por mês** (antes era
  US$ 1/mês — o valor já mudou uma vez, então **conferir na página
  de preços antes de contar com ele**). Se pedirem cartão em
  qualquer etapa, parar: não é para cadastrar cartão.
- No Free, o serviço **dorme** após 5–10 minutos sem tráfego de
  saída e acorda na próxima chamada (a primeira resposta pode
  demorar), e a região passa a ser escolhida pelo Railway. Dormindo
  não gasta crédito; acordado, consome CPU/RAM/egress do crédito.
- Acompanhar o consumo no painel (Usage/billing do workspace):
  se o crédito acabar, o serviço para até o próximo ciclo — não
  gera cobrança sem cartão/upgrade, mas o robô fica fora do ar.
- Como no Render, o IP de saída é compartilhado e pode receber
  HTTP 418/451 da Binance a qualquer momento. O backoff do robô
  evita piorar o ban, mas não garante disponibilidade.

## Vercel Hobby — Singapore (`sin1`): teste aprovado e scan

Pesquisa de 25/12/2026: o Railway é bloqueado pela Binance
(confirmação da equipe deles), então a melhor aposta gratuita sem
cartão passou a ser a **Vercel Hobby** com a função em **Singapore
(`sin1`)**. O teste único (**uma requisição pública**
`GET /fapi/v1/time`, sem chave, sem ordem, sem retry) foi feito em
25/12/2026 às 21:27 (São Paulo) e **passou**:
`{"ok": true, "status_http": 200, "outcome": "ok"}`. Com isso, o
scan completo foi adaptado para a Vercel (abaixo). Continua sem
garantia permanente: o IP de saída é compartilhado e pode ser
banido depois; o backoff e o teste manual continuam valendo.

O repositório já está preparado, sem mexer em Render/Railway:

- `api/binance_test.py` — Vercel Function em `POST /api/binance_test`.
  Exige o header `X-Run-Token` igual à variável `RUN_TOKEN`
  (401 sem token certo, 503 sem a variável). Faz **exatamente uma**
  chamada à Binance e responde JSON redigido
  (`ok`, `status_http`, `server_time` se 200, `outcome`) — nunca IP,
  headers ou token. É POST de propósito, para crawler não disparar.
- `api/health.py` — `GET /api/health` responde `{"status": "ok"}`,
  sem chamar a Binance.
- `api/scan.py` — `POST /api/scan`: scan público completo (sem
  chave, sem ordem — o cliente nasce sem credenciais, então este
  endpoint **não consegue operar** mesmo se `TRADING_ENABLED`
  mudar). Exige `X-Run-Token` igual a `RUN_TOKEN` (401/503 sem
  chamar a Binance) e responde JSON redigido: `ok`, `outcome`,
  `duration_seconds`, top candidatos (símbolo, score, direção,
  motivos resumidos) e recusas contadas. Em 429/418 responde
  `outcome: "binance_http_418"` (ou 429) com `retry_after_seconds`/
  `banned_until` quando a Binance informa, **sem retry interno**.
  Scan enxuto para IP compartilhado: triagem de todos os perpétuos
  USDT, análise profunda nos 12 melhores (+ BTC/ETH sempre, com as
  klines do regime reusadas), derivativos só nos 6 primeiros,
  chamadas públicas em paralelo (8 threads), timeout de 5s por
  chamada. Estimativa: ~64 requisições e ~160 de peso por scan
  (limite da Binance: 2400 peso/min por IP) — bem abaixo de
  300/scan. É **stateless**: backoff não sobrevive entre chamadas
  (limitação conhecida; próxima etapa pode usar armazenamento
  externo gratuito para guardar o prazo do ban).
- `vercel.json` — `regions: ["sin1"]` (o Hobby permite escolher
  **uma** região; o padrão seria `iad1`, nos EUA — **nunca usar
  `iad1`** aqui), preset **Other** (`framework: null`, para os
  arquivos de `api/` virarem funções) e `maxDuration` de 60s como
  teto de segurança (o Hobby permite até 300s com Fluid compute;
  a meta do scan é terminar em poucos segundos).

### Passo a passo (pelo celular)

1. Abrir [vercel.com](https://vercel.com) → **Sign Up** → **Continue
   with GitHub**, usando a mesma conta do repositório
   (`guilhermegrsousa10-tech`, que entra pelo Google). Escolher o
   plano **Hobby** (grátis, **sem cartão**). Se pedirem cartão ou
   plano pago, parar e avisar — não cadastrar.
2. **Add New… → Project** e importar o repositório
   `escritorio-trade-bot`. Se a Vercel pedir autorização no GitHub,
   autorizar só esse repositório.
3. Na tela de configuração do projeto: **Framework Preset: Other**
   (se aparecer outra coisa, trocar para Other), **Root Directory**
   na raiz (`./`), sem Build Command.
4. Em **Environment Variables**, cadastrar:
   - `RUN_TOKEN`: **o mesmo valor** já usado no Render e no secret
     do GitHub. Nunca mandar no chat.
   - `TRADING_ENABLED`: `false`.
   - `BINANCE_API_KEY` e `BINANCE_PRIVATE_KEY`: cadastrar só na
     etapa da chave API (seção "Execução na Vercel" abaixo), depois
     do scan aprovado. Nunca no chat.
5. Tocar em **Deploy** e esperar terminar.
6. Conferir a região: **Settings → Functions → Function Region**
   tem que estar **Singapore (`sin1`)** — o `vercel.json` já força
   isso. Se estiver `iad1` (Washington/EUA) ou qualquer outra,
   **não testar**: avisar antes, porque região errada invalida o
   teste (e EUA é região restrita para a Binance).
7. Abrir no navegador `https://SEU-PROJETO.vercel.app/api/health`:
   tem que responder `{"status": "ok"}`.
8. O teste único (`POST /api/binance_test`, 200) e o scan completo
   (`POST /api/scan`, ok em 1,44s) já passaram ao vivo em
   25/12/2026. O próximo passo é a etapa da chave API + check
   somente leitura (seção "Execução na Vercel" abaixo), ainda com
   trading desligado.

### Como ler o resultado do teste único

- **`status_http: 200` / `outcome: "ok"`** — a Binance aceitou o IP
  da Vercel em Singapore neste momento. É o sinal para seguir com
  esse executor (ainda assim, IP compartilhado pode ser banido
  depois; o backoff continua valendo).
- **`451`** — localização restrita: a função não rodou em região
  permitida (conferir se não caiu em `iad1`). Não insistir.
- **`418`** — IP compartilhado temporariamente banido por excesso
  de pedidos de outros usuários. Não repetir o teste em loop;
  esperar ou trocar de executor.
- **`403`** — bloqueio genérico (pode ser proteção da Binance ou da
  própria Vercel). Não insistir; registrar e reavaliar.

### Limites honestos da Vercel Hobby

- O plano Hobby é **grátis e sem cartão**, mas é para uso
  **pessoal/não comercial** pelos termos da Vercel; se um dia virar
  uso comercial, o plano certo passa a ser o Pro (pago).
- Funções são **stateless**: cada chamada acorda, roda e morre. Não
  há processo sempre ligado nem memória entre chamadas (backoff,
  por exemplo, não sobrevive entre invocações) — o desenho continua
  sendo o GitHub acordando o executor de tempos em tempos.
- Há limites mensais de invocações/CPU do plano Hobby e a duração
  máxima por chamada; para um scan a cada 5 minutos isso tende a
  caber, mas conferir o consumo no painel.
- Elegibilidade da conta Binance continua sendo pré-requisito:
  a Binance não oferece Futuros a residentes no Brasil e suspendeu
  Futuros na UE/Portugal em 2026. Confirmar a residência real/KYC
  antes de qualquer ordem — sem VPN/proxy nem país falso.

## Teste do scan e o despertador no GitHub

O workflow `.github/workflows/bot.yml` acorda o executor a cada
5 minutos (token num secret do GitHub, nunca no arquivo). O scan
completo foi testado ao vivo em 25/12/2026 às 21:32 (São Paulo) e
**passou**: `ok: true`, 1,44s, 517 contratos triados, 12 candidatos
na análise profunda, melhor ATUSDT LONG score 81. Trading continuou
desligado nesse teste (só leitura pública).

1. Trocar a URL do workflow para `POST /api/scan` no domínio da
   Vercel (código inteiro na conversa com o Muse; o trecho central
   é o `curl` abaixo), mantendo o header `X-Run-Token` vindo do
   secret `RUN_TOKEN`.
2. Rodar **uma vez** (**Run workflow**) e abrir o log do passo:
   tem que aparecer JSON com `"ok": true`, `"outcome": "ok"`,
   `duration_seconds` de poucos segundos e o top de candidatos.
3. Se aparecer `"outcome": "binance_http_418"` ou `451`, o IP
   compartilhado caiu em ban/restrição: **desativar o workflow de
   novo** e não ficar tentando em loop (a resposta traz
   `retry_after_seconds`/`banned_until` quando a Binance informa).
4. Só depois de um scan `ok` decidir deixar o agendamento de
   5 em 5 minutos ligado. Trading continua desligado nesta etapa:
   `/api/scan` só analisa, sem chave e sem ordens.

O trecho que acorda o executor no workflow é mais ou menos assim:

```yaml
- name: Scan na Vercel
  env:
    RUN_TOKEN: ${{ secrets.RUN_TOKEN }}
  run: |
    curl --fail-with-body --max-time 120 -sS -X POST \
      "https://escritorio-trade-bot.vercel.app/api/scan" \
      -H "X-Run-Token: $RUN_TOKEN"
    echo
```

Isso **não é HFT**: entre uma execução e outra o mercado anda sozinho,
protegido apenas pelo stop/alvo já colocados na Binance. O GitHub pode
atrasar o agendamento em horários de pico.

## Execução na Vercel: chave API, check e como ligar

Endpoints novos (todos `POST` + header `X-Run-Token`, região `sin1`):

- `api/check.py` — `POST /api/check`: **somente leitura assinada**.
  Saldo Futuros USDT, posições, modo one-way/hedge, ordens abertas e
  condicionais, resultado do dia e trava diária. Nenhuma ordem sai
  daqui. Sem secrets: `503 binance_secrets_not_configured`, sem
  chamar a Binance. Atenção: a resposta mostra o saldo (é para o
  dono conferir); se chamar pelo workflow em repositório público, o
  log fica público.
- `api/run.py` — `POST /api/run`: execução do cron. **Só opera** se
  `TRADING_ENABLED` for exatamente `true` **e** os secrets
  estiverem cadastrados; senão responde `trading_enabled: false`
  sem chamar a Binance e sem ordens.

### Etapa da chave API (pelo celular)

1. Abrir `https://escritorio-trade-bot.vercel.app/gerar-chave.html`
   e gerar o par Ed25519 **no próprio aparelho** (a página não
   envia nada para a rede). Gerar uma vez só e usar o par do mesmo
   clique.
2. Copiar a **chave pública** para a Binance: app → **Mais →
   Gerenciamento de API → Criar API** autogerada Ed25519, colando a
   pública. Permissões: **Leitura + Futuros ligados; Saque e
   Transferência desligados**.
3. Na Vercel (**Settings → Environment Variables**), cadastrar:
   - `BINANCE_API_KEY` = API Key ID que a Binance mostrar;
   - `BINANCE_PRIVATE_KEY` = chave privada inteira da página
     (com `-----BEGIN PRIVATE KEY-----` e o fim).
   Nunca mandar chave privada no chat/WhatsApp/print.
4. Fazer **redeploy** na Vercel (variável nova só vale depois do
   redeploy) e fechar a página geradora.
5. Rodar o **check uma vez** (workflow manual chamando
   `POST /api/check`, mesmo desenho do scan): tem que voltar
   `ok: true`, saldo ~5 USDT, nenhuma posição inesperada,
   `position_mode: "one_way"` e `daily_loss_lock: false`.
   Trading continua desligado nessa etapa.

### Como ligar (só depois do check ok e com decisão do dono)

1. Na Vercel, trocar `TRADING_ENABLED` para `true` e fazer redeploy.
2. Apontar o workflow do GitHub para `POST /api/run` a cada
   5 minutos (código inteiro na conversa com o Muse; o passo
   central é o `curl` para `/api/run` com o header `X-Run-Token`
   vindo do secret `RUN_TOKEN`, igual ao do scan).
3. Acompanhar os primeiros logs: `outcome` diz o que aconteceu
   (`opened_protected`, `no_opportunity`, `already_open`,
   `daily_loss_lock`, `hedge_mode_refused`, `sizing_rejected`,
   `protection_failed_closed`, `binance_http_418`...). O log do
   `/api/run` não mostra saldo.

### Como desligar rápido

- **Jeito principal:** na Vercel, `TRADING_ENABLED=false` +
  redeploy. A partir daí o `/api/run` responde
  `trading_disabled` e não chama a Binance.
- **Jeito imediato:** no GitHub, **Actions → Escritório de Trade
  Bot → três pontinhos → Disable workflow** (para o despertador).
- Desligar **não fecha** posição aberta: stop/alvo já colocados
  continuam valendo na Binance. Para sair na hora, fechar a posição
  manualmente no app da Binance.

### Como o /api/run se protege (stateless)

Nada é guardado entre chamadas: cada execução reconstrói o estado
da Binance (saldo, posições, ordens, modo, resultado realizado do
dia incluindo taxas e funding, dia no fuso de São Paulo). Recusa
Hedge Mode, posição/ordem já aberta (uma por vez) e trava diária
de −0,50 USDT. Só entra com score ≥ 72 (BTC/ETH ≥ 82), margem
isolada, risco estimado ≤ 0,10 USDT (0,25 BTC/ETH), margem ≤ 2,50
USDT e metade do saldo, stop+alvo via Algo Order `reduceOnly`
logo após a entrada; se a proteção falhar, fecha na hora e
confirma pela conta (`protection_failed_position_open` = verificar
manualmente já). `clientOrderId` determinístico por janela de
5 minutos evita duplicidade em retry do cron. Em 429/418/451 não
há retry interno — e como o prazo do ban não persiste entre
chamadas, durante um ban o workflow deve ficar desativado até o
`banned_until` passar.

Riscos honestos: alavancagem pode perder rápido; score é
heurística, não previsão; slippage pode superar o estimado; IP
compartilhado da Vercel pode ser banido de novo; entre execuções
(5 min) quem protege é só o stop/alvo na Binance; elegibilidade
da conta pela residência real/KYC continua pré-requisito (sem
VPN/proxy nem país falso). Sem promessa de lucro.


## Sinais manuais no chat (`GET /api/signal`)

A Binance bloqueou ativar Futuros na chave API pela região da conta,
então o robô **não opera**: ele só manda sinal e o Guilherme executa
manualmente no app, se decidir. O endpoint é público e sem token
(quem consulta é o Muse no chat, que não conhece o `RUN_TOKEN`),
sem secret e sem nenhuma chamada assinada.

- **Cache de 4 minutos** por instância (inclusive para erro
  418/429/451): consulta repetida devolve o mesmo resultado com
  `cached: true` e a idade, sem chamar a Binance de novo. Sem retry.
- Revisa **todos os contratos perpétuos USDT de Futuros** (só
  Futuros, LONG e SHORT — nada de Spot), com triagem leve de todos
  e análise profunda multi-timeframe nos melhores **mais BTC/ETH e
  a watchlist das famosas sempre incluída** (SOL, XRP, BNB, DOGE,
  ADA, LINK, AVAX, DOT, LTC, NEAR — atenção especial é só analisar
  a fundo toda vez, sem duplicar; o critério de sinal **não** baixa
  para elas). O JSON traz `market: "futures"`, `counts` com quantos
  contratos foram triados e `watchlist_included` com as famosas
  analisadas; sinal de famosa traz `from_watchlist: true`. Só manda sinal com
  **score ≥ 75** (BTC/ETH ≥ 78 desde a calibração de 2026-12-25,
  que mostrou o corte 82 raro demais e sem se pagar) e **sem
  rejeição dura**: esticado > 2,5 ATR da média (perseguir ativo
  esticado/score altíssimo foi o pior bucket histórico; a
  penalidade de score por esticado também ficou mais forte:
  começa acima de 2 ATR, 8 pts/ATR, teto de 18), RSI 1h extremo
  (> 78 comprando / < 22 vendendo),
  funding extremo (|funding| > 0,10%), volatilidade anormal no 1h
  ou timeframes em conflito.
- Banca atualizável todo dia via `?bankroll=NUMERO`
  (ex.: `/api/signal?bankroll=5.21`; válido de 1 a 100000, aceita
  vírgula; inválido devolve HTTP 400 sem chamar a Binance). Sem
  parâmetro, padrão **5 USDT**. O risco acompanha: **1% da banca
  informada**, margem máxima de 50% da banca e notional comum
  máximo de 2x a banca; o JSON traz `bankroll_usdt` e
  `risk_usdt`, e o cache de 4 minutos é separado por banca.
- Sinal completo para a banca informada: símbolo, lado, score,
  preço atual, entrada a mercado com validade de 10 minutos, stop,
  alvo a 4R, distância do stop, alavancagem sugerida
  (≤ 5x comum, ETH ≤ 10x, BTC ≤ 20x só para o notional mínimo),
  margem isolada, notional, quantidade aproximada respeitando
  `minNotional`/`stepSize`/`tickSize`, motivos e avisos. Risco de
  **1% da banca por sinal** (0,05 USDT na banca padrão de 5,
  incluindo estimativa de taxas) e alvo a **4R (RR 1:4, escolhido
  por Guilherme em 2026-12-25)**; o JSON traz `risk_pct: 1` e
  `rr: 4`. O teto de 1% nunca é furado: só
  emite se o notional mínimo do contrato permitir risco total
  (stop + taxas estimadas de 0,10% ida/volta) ≤ 1% da banca —
  ex.: banca de 5, contrato comum de 5 USDT com stop de até
  ~0,9% cabe; stop maior estoura e o sinal vem `null` com o
  motivo, sem aumentar o risco escondido. BTC (notional mínimo
  50) e ETH (20) ficam fora na prática com banca pequena; banca
  maior pode viabilizá-los.
  `signal_id` determinístico (símbolo+lado+janela de 15 min) evita
  mandar o mesmo sinal duas vezes no chat.
- Sem oportunidade que passe em tudo: `signal: null`, resumo do
  melhor candidato e o motivo. Dimensionamento recusando também
  vira `signal: null` com o motivo.
- Execução manual é decisão do Guilherme: conferir preço no app,
  margem isolada, 1 posição por vez, stop/alvo logo após abrir.
  Sinal é heurística, não previsão; sem promessa de lucro.

## Como rodar manualmente (local)

- `python bot.py check` — só leitura; sem secrets, avisa e termina.
- `python bot.py scan` — scanner completo; só opera se
  `TRADING_ENABLED=true`, secrets presentes e todas as travas passarem.
- `python bot.py backtest` — avaliação histórica walk-forward simples.
- `python server.py` — sobe o servidor HTTP local (porta via `PORT`).

## Backtest

`python bot.py backtest --symbols BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT`

Sinal calculado só com candles passados, entrada no candle seguinte,
stop/alvo por ATR, custos estimados e resultado em R. Serve para detectar
estratégia quebrada — passado não garante futuro.

## Fontes oficiais Binance consultadas

- Assinatura e segurança de endpoints (Ed25519, `X-MBX-APIKEY`):
  https://developers.binance.com/docs/binance-spot-api-docs/testnet/rest-api/request-security
- Ordens condicionais migraram para Algo Order (`POST /fapi/v1/algoOrder`,
  `triggerPrice`, `reduceOnly`):
  https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order
- Changelog da migração das ordens condicionais USDⓈ-M:
  https://developers.binance.com/docs/derivatives
- Filtros de símbolo (`PRICE_FILTER`, `LOT_SIZE`, `MIN_NOTIONAL`):
  https://developers.binance.com/docs/derivatives/usds-margined-futures/common-definition
- Exchange info e market data USDⓈ-M:
  https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information
- Long/short ratio e dados de derivativos:
  https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Symbol-Price-Ticker

## Limitações honestas

- Repositório público: **código e logs das execuções são públicos**.
  Por isso o robô nunca imprime saldo, margem, PnL detalhado, IDs de
  ordens, API key ou assinatura. Os secrets ficam só no painel do
  executor (Render/Railway; e o `RUN_TOKEN` também num secret do
  GitHub), fora do código.
- **A Binance recusou o IP do GitHub Actions com HTTP 451** no teste
  real (localização restrita) e **os IPs compartilhados do Render em
  Singapore e Frankfurt com HTTP 418** (ban temporário por excesso de
  pedidos de outros usuários do mesmo IP; Frankfurt banido até
  2026-12-27T03:38:00Z). O Railway foi descartado (a Binance bloqueia
os IPs deles, segundo a própria equipe), então o próximo teste é a
Vercel Hobby em `sin1`, com uma única requisição pública. Se ela
  também receber 418/451 depois, o `/api/scan` responde
  `outcome: "binance_http_418"`/`451` e será preciso esperar o ban
  ou outra região/servidor permitido — sem VPN/proxy para burlar a
  restrição. Na Vercel o backoff não persiste entre chamadas
  (stateless), então o workflow deve ser desativado durante um ban
  até existir armazenamento externo para o prazo.
  IP compartilhado de plano free pode voltar a ser banido a qualquer
  momento; o backoff evita piorar, mas não garante disponibilidade.
- Planos free (Render e Railway): o serviço dorme sem tráfego e a
  primeira chamada pode demorar (cold start). O estado do `/status`
  zera a cada reinício/deploy. No Railway, o crédito do Trial/Free é
  limitado e o serviço para quando ele acaba.
- Score é heurística explicável, não previsão. Indicadores atrasam.
- Slippage real pode superar o estimado, principalmente em notícia.
- Se a Binance mudar endpoints/permissões, o modo `check` deve ser rodado
  antes de qualquer liberação de trading.

## Preço atual (`GET /api/price?symbols=ETHUSDT,BTCUSDT`)

Endpoint público, sem token e sem secrets, só leitura da Binance
Futuros (ticker price): devolve o preço atual de até 5 símbolos
USDT validados (`^[A-Z0-9]{2,20}USDT$`), com cache de 30s por
instância e sem retry em 418/429/451 (`outcome: "binance_http_418"`
etc.). Serve para o Muse atualizar o Guilherme no chat sobre as
operações abertas. Não opera e não lê conta nenhuma.

## Análise a fundo sob demanda (`GET /api/analyze?symbols=SOLUSDT,XRPUSDT`)

Endpoint público, sem token e sem secrets: roda a mesma análise
profunda do scanner (multi-timeframe 15m/1h/4h, score 0-100
explicável por departamento, motivos, penalidades/rejeições e
rejeições duras, funding/derivativos e regime BTC/ETH) só nos
símbolos pedidos — até 10 pares USDT de Futuros perpétuo, na ordem
pedida. Cache de 4 minutos por conjunto de símbolos e sem retry em
418/429/451. Serve para o Guilherme pedir as criptos famosas a
fundo no chat (Solana, XRP etc.). Não é sinal e não opera: o sinal
manual com corte/dimensionamento continua sendo o `/api/signal`.
