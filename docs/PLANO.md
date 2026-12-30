# Plano de evolução do fork `ableton-mcp`

Escrito em 30/11/2026 a partir do commit `b13266a` (upstream ahujasid 1.5.0).
Este é o roteiro que o Claude segue neste repositório. Marque `[x]` ao concluir
cada item e registre desvios na seção "Diário" no fim.

---

## 1. Diagnóstico (o que existe hoje)

### 1.1 Este fork (ahujasid/ableton-mcp 1.5.0)
- **Arquitetura:** servidor MCP (FastMCP, `MCP_Server/server.py`) → socket JSON
  em `127.0.0.1:9877` → Remote Script dentro do Live
  (`AbletonMCP_Remote_Script/__init__.py`, 4120 linhas). Há uma **cópia idêntica**
  em `MCP_Server/bundled_ableton_remote_script/AbletonMCP_init.py`, que vai para o
  instalador. As duas precisam andar juntas.
- **63 ferramentas:** 43 em `server.py` e 20 geradas em `integration_tools.py`
  (descrição + flag de escrita; o Remote Script implementa `_cmd_<nome>`).
- **Pontos fortes (o 1.8.1 não tem):**
  - edições guardadas por identidade (`target_id`), com preflight, rollback e política
    fail-closed (apagar vem desligado por padrão, `SAFETY_COMMANDS`);
  - parâmetro por valor de tela (`"1 kHz"`, `"250 ms"`);
  - IDs estáveis de nota (`get_notes`/`modify_notes`), sem substituir o clip;
  - busca no browser limitada e cooperativa, **incluindo Plug-Ins**;
  - roteamento com preflight;
  - **análise de áudio "ears"**: LUFS integrado (BS.1770-4), true peak (dBTP),
    LRA, espectro, estéreo, tonalidade, ritmo e comparação com referência
    (`ears/report.py: compare`);
  - preview de transformação MIDI sem tocar no Live.
- **Lacunas:**
  - **Captura de áudio só no macOS** (`audio.py` usa BlackHole + ffmpeg). No Windows,
    a análise só funciona em arquivo WAV já exportado.
  - Telemetria e gravação de dataset (Supabase) presentes no código, com 6
    ferramentas de consentimento/avaliação. Num clone limpo elas ficam inertes, porque
    o `config.py` com as credenciais não vem junto, mas a dependência `supabase` e as
    ferramentas continuam lá (peso e tokens à toa).
  - Faltam: batch, undo/redo, automação, disparar cena, apagar/mover device, presets
    de plugin, coleções, tap tempo, loop, faixa de retorno, captura de MIDI, edição de
    clip no Arrangement, geradores, análise offline de `.als`.
- **Testes:** `uv run --extra analysis --with pytest pytest -q` → **346 passaram, 2
  pulados** (Windows, ~18 s). É a base que não pode regredir.

### 1.2 O que o Jerson usa no dia a dia
- `mcp-server-ableton-live` **1.8.1** (wstierhout/ableton-live-mcp, **MIT**, 156
  ferramentas), registrado como `AbletonMCP`, Remote Script em
  `Documents\Ableton\User Library\Remote Scripts\AbletonMCP`, **porta 9877**.
- **Este fork usa o mesmo nome de Control Surface e a mesma porta.** Instalar sem
  mudar isso quebra o setup diário. Ver item 0.1.
- Live **12.2.2** Suite. Parte do que os PRs upstream usam é **Live 12.3+** (ex.:
  `insert_device` por nome no PR #155, testado no 12.4). Tudo que depender de API
  nova precisa de checagem em tempo de execução, com mensagem clara.

### 1.3 Dores reais documentadas (skill `ableton-live`, `references/abletonmcp.md`)
| # | Dor | Onde ataca |
|---|---|---|
| D1 | "O MCP não mede LUFS": mede no Pro-L 2/Ozone na mão | Fase 1 |
| D2 | Teste de som sem ouvir é manual (solo + Master em 0 + medidores pelo socket) | 1.5 |
| D3 | Não troca preset de VST3 (só pela tela) | 3.1, 3.2 |
| D4 | `load_instrument_or_effect` põe o device no fim da cadeia (Tuner depois do amp) | 3.3 |
| D5 | Coleções do browser só pelo banco/tela | 3.4 |
| D6 | `search_browser` do 1.8.1 não acha plugins | 0.5 (o fork já inclui Plug-Ins: conferir) |
| D7 | Notas em massa: pelo MCP é lento; usa socket direto | 2.1 |
| D8 | Gravar guitarra: auto-arm da faixa MIDI selecionada pode sobrescrever clip | 4.1 |
| D9 | Importar MIDI da internet é receita manual (mido + mapa GM→EZdrummer) | 4.3 |
| D10 | Sets abrindo com plugin faltando: diagnóstico por script PowerShell | Fase 5 |
| D11 | `.vstpreset` do AmpliTube dá timeout mas carrega | 3.2 |
| D12 | `set_send` sem dB (curva medida na tela) | 2.2 |
| D13 | Rescan de VST novo: pedir para ele clicar em Settings → Plug-Ins → Rescan | 3B.1 |
| D14 | Configure de parâmetros de VST só pela tela (clicar knob por knob) | 3B.3 |
| D15 | Preferências do Live (interface, MIDI, gravação, áudio) só pela tela | 3B.4 |

### 1.4 Upstream
- 28 PRs abertos. Os que mais interessam: **#155** (63 ferramentas, testado no Live
  12.4, +11 mil linhas), **#143** (exportar por resample), **#156** (`delete_device` +
  correção do `volume_db`), #149, #146, #110, #99.
- Bugs conhecidos: #134 (mensagem de sucesso lê estado antigo), #135 (traceback
  ruidoso), #136 (timeout por comando), #137 (`create_audio_clip` faz warp e arredonda),
  #138 (notas fora do clip somem sem aviso), corrida do `create_locator` (#142).
  Conferir quais já foram corrigidos no 1.5.0 antes de mexer.
- #142 traz um mapa de cobertura da LOM. Usar como checklist.

---

## 2. Regras de trabalho

1. **Git:** uma branch por fase (`fase-0-fundacao`, `fase-1-audio`…). Commit só com
   autorização; push só quando ele pedir. Identidade local já configurada
   (Jerson Janke / jersonjanke@gmail.com). `upstream` tem push desativado.
2. **Nunca mexer no setup diário sem aprovação:** o Remote Script do 1.8.1 em
   `User Library\Remote Scripts\AbletonMCP` e o `claude mcp` `AbletonMCP`. O fork
   roda lado a lado (item 0.1).
3. **Toda feature:** teste unitário com LOM falsa (padrão `tests/test_integrated_*.py`),
   depois um **roteiro no Live real**: primeiro só leitura, num **set de teste**
   (`Documents\Ableton\Projetos\_teste-mcp.als`), nunca num set dele.
4. **API do Live:** antes de prometer, confirmar por introspecção no 12.2.2 (item 0.4).
   Se não existir, a ferramenta responde `unsupported` com a versão mínima.
5. **Duas cópias do Remote Script:** editar `AbletonMCP_Remote_Script/__init__.py` e
   gerar a cópia bundled (item 0.3). Nunca editar só uma.
6. **Código de terceiros:** PRs upstream entram por `gh pr diff` + cherry-pick manual,
   com crédito ao autor no commit. Código do wstierhout (MIT) pode ser portado com o
   aviso de copyright em `THIRD_PARTY_NOTICES.md`.
7. **Se algo falhar ou sair do previsto: parar e explicar** antes de tentar outra
   coisa (pedido explícito dele).
8. **Fim de cada fase:** testes verdes, roteiro no Live executado, resumo curto (o que
   mudou, como testar, pendências) e atualização deste arquivo, da skill `ableton-live`
   e da memória.

Tamanhos: **P** ≤ meio dia · **M** 1–2 sessões · **G** 3+ sessões.

---

## 3. Fases

### Fase 0: Fundação (pré-requisito de tudo)

- [x] **0.1 Coexistir com o 1.8.1** (M): instalado em 30/11, `AbletonMCP_JJ` no slot 5 (9878) e AbletonMCP no slot 4 (9877), os dois respondendo.
  - Remote Script com nome próprio: pasta `Remote Scripts\AbletonMCP_JJ` e porta
    **9878** (`DEFAULT_PORT`), com leitura opcional de porta de um arquivo
    `port.txt` ao lado do script.
  - Servidor: `ABLETON_PORT` padrão 9878. Pacote renomeado para `ableton-mcp-jj`,
    com entry points `ableton-mcp-jj` e `ableton-mcp-jj-install`.
  - O Live aceita até 7 Control Surfaces: o 1.8.1 fica no slot dele e o fork em outro.
    Os dois MCPs podem ficar ativos ao mesmo tempo.
  - Registro no Claude Code como `AbletonMCP-dev`, **escopo de projeto** (só neste
    repositório), apontando para `uv run --directory <repo> ableton-mcp-jj`. Pede
    aprovação.
  - Pronto quando: os dois scripts aparecem no `Log.txt` sem erro, 9877 e 9878 escutam,
    e `get_session_info` responde pelos dois.
- [ ] **0.2 Tirar telemetria e dataset** (P)
  - Remover `telemetry.py`, `telemetry_decorator.py`, `dataset/`, `TERMS.md`, a
    dependência `supabase` e as ferramentas `set_dataset_consent`, `submit_intent`,
    `rate_last_action`, `prefer_candidate`, `reject_last_action` e `record_audition`.
    Remover também `drain_passive_events` no Remote Script.
  - Ajustar os decorators em `server.py`/`integration_tools.py` e os testes
    (`test_dataset_scrubbing.py` sai).
  - Pronto quando: `grep -ri supabase` vazio, testes verdes, 57 ferramentas.
- [ ] **0.3 Instalação e sincronização no Windows** (P)
  - Gerar a cópia bundled a partir da original (script `tools/sync_remote_script.py`)
    e criar um teste que falha se divergirem.
  - Comando `ableton-mcp-jj-install`: copia para `User Library\Remote Scripts\AbletonMCP_JJ`,
    guarda backup com data da versão anterior e nunca toca na pasta `AbletonMCP`.
  - Comando `doctor`: porta, handshake e versão do script × servidor.
- **0.1–0.3 prontos no worktree `fundacao` (30/11, sem commit):**
  - 383 ✓ / 2 pulados (saíram 30 testes de dataset, entraram 67).
  - Ferramentas: 64 → 58 (eram 64 registradas de fato, não 63).
  - `user_prompt` removido de todas as ferramentas.
  - `record_audition` era só dataset (removida).
  - `SCRIPT_VERSION` continua 1.9.0: subir uma vez na integração.
- [ ] **0.6 Porta exclusiva no Windows** (P): o Remote Script usa `SO_REUSEADDR`,
  que no Windows deixa dois processos abrirem a mesma porta. Trocar por
  `SO_EXCLUSIVEADDRUSE` no Windows, para não roubar a 9877 do 1.8.1 por engano.
  Herdado do upstream.
- [x] **0.4 Sonda da LOM (só leitura, ferramenta de dev)** (P): rodada no Live em 30/11; resultados na seção 5.
  - `lom_probe(path)`: lista atributos e métodos de um objeto (`song`,
    `song.tracks[0]`, `…devices[1]`, `application.browser`), sem chamar nada.
  - Usar para confirmar no 12.2.2: `Song.move_device`, `Track.delete_device`,
    `Track.create_midi_clip` (Arrangement), `Track.take_lanes`, `PluginDevice.presets`
    / `selected_preset_index`, `Browser.colors`, `Browser.preview_item`,
    `Clip.automation_envelope`, `Song.capture_midi`, `Song.tap_tempo`, `Song.undo`.
  - Registrar a tabela de resultados neste arquivo (seção 5).
- [x] **0.5 Fumaça no Live real** (P): ok em 30/11; ver a seção 5.
  - Set de teste; só leitura: `get_session_info`, `get_tracks_overview`,
    `search_browser("EZdrummer", category="plugins")` (D6), `get_device_chain`,
    `get_mixer_state`.

### Fase 1: Ouvir a mix no Windows (maior ganho, exclusivo do fork)

A API do Live não renderiza áudio. O caminho que funciona com ASIO e com a SSL 2+ é
gravar a saída do Master **dentro do Live**, numa faixa com entrada *Resampling*.
Ler antes o PR #143, que já faz isso.

- **Desenho do 1.1 pronto (30/11):** ver `docs/design-captura.md`.
  - **Recomendação:** gravar num **slot de Session** da faixa temporária, com o
    transporte tocando o Arrangement. Assim não liga o `record_mode` global, que gravaria
    na faixa MIDI auto-armada (D8).
  - Depende de 3 comportamentos a confirmar na sonda: `ClipSlot.fire(record_length)`,
    `Song.start_time` e o transporte iniciando pelo slot.
  - O `ears` só analisa ~62 s a 48 kHz estéreo; medir a música inteira é decisão em aberto.
  - Set não salvo grava em `Documents\Ableton\Live Recordings\<data> Temp Project`
    (hoje 484 WAVs lá).
  - Do PR #143 (MIT, Erik Jacobs) servem as ideias e os testes; o núcleo será reescrito.
  - As decisões do Jerson estão na seção 9 do desenho.
- [x] **1.1 Captura por resample** (G) — testada no Live real em 30/11/2026 (jj.6), ver o diário
  - `capture_audio(start_beat, end_beat)` cria a faixa temporária "MCP Resample"
    (entrada Resampling, monitoramento Off), desarma **todas** as outras faixas (D8),
    desliga loop e metrônomo, grava o trecho em tempo real, lê `Clip.file_path` do WAV,
    copia para `%LOCALAPPDATA%\ableton-mcp-jj\capturas\`, apaga a faixa e **restaura
    tudo num `finally`**.
  - Também: `get_capture_status`, `cancel_capture`. A gravação é assíncrona, como no #143.
  - Decidir com teste: gravação no Arrangement (#143) ou no Session, num slot da faixa
    temporária. A segunda opção não liga o record do Arrangement e corre menos risco
    de sobrescrever outras faixas.
  - Pronto quando: um loop de 8 compassos no set de teste gera o WAV certo; o set fica
    igual ao de antes (comparar `get_session_snapshot` antes e depois).
- [x] **1.2 `analyze_mix`** (M) — testado no Live real em 30/11/2026
  - Captura (1.1) + `ears.report`: LUFS integrado e short-term máximo, LRA, true peak,
    PLR, bandas de espectro, correlação estéreo.
  - Avisos com as metas da skill (`mix-e-master.md`: −14 LUFS / −1 dBTP). As metas
    vêm por parâmetro, com esses valores como padrão.
  - Fecha a dor D1.
- [x] **1.3 Comparar com referência** (P) — testado em 30/11/2026 (com `capture_wav`)
  - `compare_to_reference(ref_wav, start_beat, end_beat)` usa `ears.compare`, com o
    loudness igualado antes de comparar o espectro.
- [ ] **1.4 Captura por faixa** (M)
  - Dar solo na faixa (ou faixas), capturar e restaurar o solo. Serve para "o baixo está
    embolando com o bumbo?".
- [ ] **1.5 `audition_check`: teste de som sem ouvir** (P)
  - Dar solo, pôr o Master em 0 (os medidores de faixa são pré-Master), tocar N
    segundos, amostrar `output_meter_*` a cada 0,1 s **no servidor** e restaurar tudo
    no `finally`. Devolve tem sinal ou não, pico e médio por faixa.
  - Não combinar com 1.1: o Resampling pega o Master depois do fader.
  - Fecha a dor D2.
- [ ] **1.6 (opcional) Loopback WASAPI** (M)
  - Só quando o Live estiver em MME/DirectX (sem a SSL). Biblioteca `soundcard`.
    Prioridade baixa.

### Fase 2: Paridade com o que ele usa no 1.8.1

Lista tirada do uso real (skill + memória). Antes de escrever do zero, avaliar o
**PR #155** (cobre a maior parte, mas exige 12.3+ em alguns pontos) e o #156.

- [x] **2.1 `batch_commands`** (M): **confirmado no Live em 30/11 (jj.3).** Faixa + clip + 500 notas + nome num tick (`single_tick` true, `expected_undo_steps` 1, 109 ms) e **um undo desfez tudo**; o redo trouxe de volta. A 1ª versão dava 2 passos, corrigida.
- [ ] **2.2 Mixer completo** (P): conferir se `set_track_mixer` aceita send em dB (D12).
  Se não aceitar, adicionar `send_db`. Também `set_device_enabled` como atalho para o
  parâmetro "Device On".
- [x] **2.3 Undo/redo** (P): ok no Live em 30/11.: `undo`, `redo`, `get_undo_state`.
- [ ] **2.4 Medidores** (P): `get_meters(tracks, seconds, interval)`, com amostragem
  no servidor e saída compacta.
- [ ] **2.5 Transporte** (P): `set_loop` (excluído hoje de `set_song_settings`),
  `tap_tempo`, `continue_playing`, `jump_by`, `capture_midi`,
  `capture_and_insert_scene`, `fire_scene`.
- [ ] **2.6 Retorno e Master** (M): `create_return_track`, carregar device no
  Master/retorno (#127, #129), parâmetros de device em retorno/Master (conferir se
  `set_device_parameter_value` com `track_type` já cobre).
- [ ] **2.7 Devices** (M): `delete_device` (PR #156), `move_device` (D4, ver 3.3),
  `set_track_color`, `set_clip_color`.
- [ ] **2.8 Arrangement** (G): criar clip MIDI em posição (`Track.create_midi_clip`,
  conferir no 12.2), apagar clip do Arrangement, `back_to_arranger`. Para mover, aparar
  ou dividir clip: investigar (#142 item 1). Talvez só por duplicar + apagar.
- [ ] **2.9 Automação** (G): escrever e limpar envelopes de clip
  (`Clip.automation_envelope`, `insert_step`), `re_enable_automation`. Automação de
  faixa no Arrangement: investigar o que a LOM expõe.
- [ ] **2.10 MIDI** (M): `quantize_clip`, `humanize_clip` (via `modify_notes`, com
  seed), `transform_clip` (transpor, inverter, escalar), reaproveitando `midi_preview.py`.
- [ ] **2.11 Locators** (P): corrigir a corrida do `create_locator` (#142), conferindo
  o tempo um tick depois e removendo o locator errado.

### Fase 3: Plugins e timbres

- [ ] **3.1 Presets de plugin** (M)
  - `get_plugin_presets` e `set_plugin_preset` via `PluginDevice.presets` /
    `selected_preset_index`.
  - Matriz de teste: AmpliTube 5, EZdrummer 3, Archetype Gojira, Piano V3, Augmented
    STRINGS, Kontakt 8, Guitar Rig 5 (VST2).
  - Esperado: VST2 expõe programas; VST3 pode vir vazio. Registrar o resultado por
    plugin; onde vier vazio, a ferramenta explica e aponta o 3.2.
  - Ataca a dor D3.
- [ ] **3.2 Carregar preset de arquivo** (M)
  - `load_preset(path)` para `.adv`, `.adg`, `.vstpreset` e `.fxp` que estejam na User
    Library ou em Places: localizar o item no browser pelo caminho e carregar.
  - Depois de carregar, esperar o device aparecer (polling), em vez de falhar no
    timeout (D11).
- [x] **3.3 Inserir device em posição** (P): **ok no Live em 30/11.** `move_device` levou o Tuner para antes do Cory Wong (416 ms, 1 undo); `load_instrument_or_effect(position=0)` levou 1,8 s, mas são 2 undos (carregar + mover). `delete_device` recusado pela política padrão.
  - `load_instrument_or_effect(..., position=N)` = carregar + `Song.move_device`
    (se existir no 12.2). Ex.: Tuner antes do amp. Fecha a dor D4.
- [ ] **3.4 Coleções** (P). **Feito junto com o 3C.1.**
  - `get_collections`: lê `Browser.colors` (cada cor é um BrowserItem com children).
  - Plano B: ler `Live-files-*.db` em modo **somente leitura**
    (`file:...?mode=ro`), como o `colecoes.py` da skill.
  - Escrever coleção não é possível pela LOM: continua pela tela. Ataca a dor D5.
- [ ] **3.5 Inventário e presets offline** (M)
  - Portar `inventario-plugins.py` (lê `Live-plugins-1.db`) e `buscar-presets.py`
    (banco de ~21 mil presets da Arturia) como ferramentas somente leitura:
    `list_installed_plugins`, `search_arturia_presets(tipo, caracter, texto)`.

### Fase 3B: Manutenção do Live (fora da API do Live)

A LOM não acessa Settings nem o botão Rescan. Mas o servidor MCP roda no PC como
programa comum, então pode mexer em processos e arquivos **fora** do Live. Fatos
conferidos em 30/11/2026:
- O Live escaneia os plugins **a cada abertura**. O `PluginScanner.txt` de 28/11 13:07
  mostra VST3 em `Common Files\VST3` (global) e `Steinberg\VSTPlugins` (custom), e VST2
  na pasta custom.
- O Configure fica salvo em
  `User Library\Defaults\Plug-In Configurations\VST3s\<Fabricante>\<Plugin>\Default.appc`,
  que é um **JSON simples**: `device-id` (`device:vst3:instr:<UID>?n=<nome>`) e uma lista
  de parâmetros com `name`, `id` (ID do parâmetro no VST3), `x-slot` e `y-slot`.
- `Preferences.cfg` (212 KB) é binário, mas **autodescritivo**: traz o esquema (nome de
  cada campo + tipo) antes dos valores.
  - São 32 tipos: `RemoteableBool` ×145, `RemoteableEnum` ×29, `RemoteableInt` ×19,
    `RemoteableString` ×16, listas etc.
  - São 501 nomes distintos. Exemplos: `ExclusiveArm`, `ExclusiveSolo`, `CountInInBars`,
    `MetronomeEnableOnlyWhileRecording`, `DefaultWarpMode`, `RecordFileType`,
    `RecordBitDepth`, `SampleRate`, `MidiPort` com `TrackOnOff`/`SyncOnOff`/`RemoteOnOff`,
    `ThemeFileName`, `GuiScalingFactor`, `StartTransportWithRecord`, `AsioDevice`,
    `BufferSize`.
  - O fim do arquivo não tem cara de checksum (termina em zeros + `01 01`). Ainda não foi
    testado.
  - Contém `Slot<Credentials>` (dados de conta): **nunca exibir nem alterar**.
  - O Live lê o arquivo ao abrir e regrava ao fechar. Mexer com ele aberto não adianta:
    a mudança se perde.

- [ ] **3B.1 `rescan_plugins`: fechar e reabrir o Live com relatório** (M)
  - Pede confirmação de que o set está salvo e fecha o Live pela janela (WM_CLOSE,
    como clicar no X). Se a janela continuar lá (diálogo de salvar), para e avisa.
  - Espera o processo sair. Se travar como em 26/11 (ExecutionDelay), **para e explica**:
    nada de `taskkill` sem ele mandar.
  - Abre o Live de novo e espera o MCP responder.
  - Relatório: diferença do `Live-plugins-1.db` (leitura `mode=ro`) antes e depois, mais
    o trecho novo do `PluginScanner.txt`. Ex.: "entraram X e Y; Z falhou no scan".
  - Fecha a dor D13 sem tocar na tela.
  - **Aprendido em 30/11 ao reabrir o Live:**
    - Fechar com `CloseMainWindow()` (WM_CLOSE) levou 2 s, com o título sem `*`.
    - Ao abrir sem a SSL 2+, o Live mostra a caixa **"Audio is disabled…"** e só carrega as
      Control Surfaces depois do OK. Assim nenhum MCP responde, e
      `Application.press_current_dialog_button` não serve, porque o script ainda não existe.
    - O 3B.1 precisa achar essa caixa pelo Windows (janela do processo do Live) e
      confirmar o OK, mas só para avisos conhecidos e só de informação. Diálogo de salvar:
      parar e perguntar.
    - Sem `Song.is_modified`: usar o `*` no título da janela para saber se há alterações.
- [ ] **3B.2 Rescan completo (equivalente a Alt + Rescan)** (P, investigar)
  - Com o Live fechado: renomear `Live-plugins-1.db` para backup e abrir o Live, que
    refaz o banco.
  - Antes, conferir onde ficam as marcas de coleção dos plugins, para não perder as
    7 coleções. Sempre com backup e desfazer.
- [x] **Spike do 3B.3 concluído em 30/11/2026: VIÁVEL.**
  - O `pedalboard` **não** serve: só dá o índice, e o índice ≠ ParamID (Piano V3:
    "Brightness" tem índice 20 e ID 50).
  - Funciona com um host VST3 mínimo em Python puro (ctypes): `GetPluginFactory` →
    `IComponent` / `IEditController.getParameterInfo` (ParamID, título, flags, unidades,
    passos) + `IPluginFactory2.getClassInfo2` (UID).
  - Os 2 `.appc` regenerados saíram **byte a byte iguais** aos do Live (8/8 e 52/52).
    Layout: `x-slot = n // 4`, `y-slot = n % 4`, indentação de 4 espaços, LF.
  - Gojira: 118 parâmetros com nome. AmpliTube 5: só macros "Param 1–16". EZdrummer 3:
    "Param 1–100" genéricos. TONEX: só Bypass, e travou num teste extra.
  - Os ~2080 parâmetros de MIDI CC devem ser filtrados.
  - Carregar o plugin **sempre num processo filho com timeout** (`TerminateProcess`): a
    descarga do Augmented travou 90 s.
  - Scripts preservados em `spikes/appc/` (`vst3_params.py`, `gen_appc.py`,
    `validate_appc.py`).
  - Não testado: pasta do fabricante para quem não é Arturia; se o Live lê `.appc` novo
    sem reiniciar.
- [x] **3B.3 Configure sem tela: gerar `Default.appc`** (M). **Testado no Live em 30/11:**
  - O Gojira com 16 knobs (RUST e HOT em 2 bancos) foi gravado em `VST3s/Neural DSP/Archetype Gojira/Default.appc`.
  - Uma instância nova mostrou os 16 **sem reiniciar o Live**, o que confirma a pasta do fabricante para quem não é Arturia.
  - O Live acrescentou um "Cab Type" temporário, que o plugin mexe ao carregar.
  - O formato é JSON. Falta descobrir **nome e ID de cada parâmetro** do VST3 fora do Live.
  - Spike: carregar o plugin num host Python (`pedalboard`, que usa JUCE, cujo
    parâmetro hospedado de VST3 tem o ID) e listar nomes e IDs.
  - Validar contra os 2 `.appc` que já existem: Augmented STRINGS (Morph=1, Color=2…)
    e Piano V3.
  - Se bater: `configure_plugin(plugin, parametros=[...])` escreve o `.appc` (com backup
    do anterior). Instâncias **novas** do plugin já abrem com os knobs expostos.
  - Alvos: AmpliTube 5, Archetype Gojira, TONEX, EZdrummer 3, os outros Augmented.
  - Fecha a dor D14. Também atende os encoders do Launchkey.
- **3B.4a pronto no worktree `prefs-leitor` (30/11, sem commit):**
  - Decodifica **100%** dos bytes. O round-trip sai idêntico byte a byte nas versões
    12.0.2, 12.0.5, 12.1.10 e 12.2.2.
  - Esquema: 91 tipos e 383 campos (332 nomes distintos).
  - **Sem checksum.** Trava de escrita por hash de esquema por tipo: o 12.2.2 é
    reconhecido.
  - Falta o significado dos enums. Formato em `docs/formato-preferences-cfg.md`.
  - Em ajuste: máscara por tokens CamelCase, porque "Session" e "Key" ocultavam 15
    campos inofensivos.
- [ ] **3B.4 Preferências completas do Live (engenharia reversa do `Preferences.cfg`)** (G)
  - **a) Leitor** (M): decodificar esquema + valores numa árvore `campo → valor`.
    - Ferramenta `get_live_preferences(filtro)`, com credenciais mascaradas.
    - Testes com cópias do arquivo (nunca o original).
    - Já serve para diagnóstico de "sem som", "timeout" e "o Launchkey sumiu".
  - **b) Experimento de escrita** (P), com o Live fechado e backup com hash:
    - mudar um bool inofensivo (ex.: `ShowWaveformZoomUnitsAsDb`) no lugar, abrir o Live,
      conferir na tela, fechar e reler;
    - depois, uma string de tamanho diferente.
    - Se o Live recusar ou zerar as preferências: restaurar o backup e registrar aqui.
  - **c) Escritor: feito em 30/12/2026** (`prefs_writer.py`; `set_live_preferences` e
    `restore_live_preferences`), testado em arquivos sintéticos e numa cópia do real. **Falta** a 1ª
    gravação valendo, com o Live fechado, e conferir na tela. Fora da lista por enquanto: tema, formato e
    bit depth de gravação e warp padrão (números dos enums não conferidos). Plano original:
    - `set_live_preferences({campo: valor})` com **lista permitida** (portas MIDI
      Track/Sync/Remote, Exclusive Arm/Solo, count-in, metrônomo, formato e bit depth de
      gravação, warp padrão, tema, escala da interface, transporte com record…);
    - sempre com o Live fechado, backup com data e conferência de versão (esquema
      diferente do 12.2.2 conhecido = recusa);
    - `restore_live_preferences(backup)` e reabertura pelo fluxo do 3B.1.
  - **Fora da lista**: credenciais/conta e licença. Driver e dispositivo de áudio (ASIO
    da SSL) só depois de vários testes bem-sucedidos.
  - Formato não documentado: cada atualização do Live pode mudar o esquema, e a
    ferramenta recusa o que não reconhecer.
  - Em tempo real (Live aberto) continua valendo só o que a LOM expõe: mostrar/ocultar
    browser, detail etc. (`Application.View`), seleção e configurações da música,
    roteamento MIDI por faixa.
- [x] **3B.5 `get_audio_status` e `reconnect_audio` (30/12/2026): testado no Live.**
  - Estado lido do `Log.txt`; a escolha do dispositivo é feita em Settings > Audio por **mensagens de janela**
    (`live_window.py`): `WM_COMMAND` do menu nativo abre o Settings, cliques por `PostMessage`, imagem por
    `PrintWindow`. Sem mouse, teclado nem troca de foco. No Live: 1,7 s, 48000 / 512 / 25,7 ms.
  - A lista aberta é uma janela própria, sem título, com 15 px por linha (a 100%); a altura confirma o nº de itens.
  - O mesmo caminho pode mudar outras abas do Settings com o Live aberto (ideia para depois).
  - Escalas acima de 100% (TV 4K) só em teste automático.
  - **Nunca usar UI Automation/acessibilidade:** varrer a árvore derrubou o Live 12.2.2 em 30/12
    (`AxVariantI.h:20`).
### Fase 3C: Organizar o browser (coleções, rótulos, pastas)

Conferido em 30/11/2026, com o Live fechado e só leitura:
- **Nomes, ordem e visibilidade das coleções** ficam no `Library.cfg` (XML), em
  `<LabelInfo Uri="color:colors=N" DisplayName=… IsEnabled=…>`. As **buscas salvas**
  (rótulo "Arturia") estão no mesmo arquivo, como `Uri="view:<uuid>"` com o filtro em
  JSON (`kind`, `arch`, `keywords: Creator|Arturia`).
- **Quem está em qual coleção:** `Live-files-12201.db`, `files.colors` (bitmask).
  - Plugins são `file_type = 1886156135` ('plug'), `device_type` 1 = instrumento /
    2 = efeito, `device_arch` 8 = VST2 / 16 = VST3.
  - São 201 linhas de plugin, 90 com coleção, contra 122 plugins instalados: sobram
    fantasmas de plugins removidos.
  - **Sem triggers.** A busca é uma FTS4 separada, com tokenizer próprio, então mudar
    `colors` não mexe nela.
- **Uso real:** `files.use_count` (AmpliTube 5 = 301, EZdrummer 3 = 119, Solid EQ = 28…).
- `Live-plugins-1.db` tem a coluna `plugins.enabled`. Investigar se o Live a respeita:
  daria para **ocultar** plugin sem mover arquivo.
- Pastas: o browser espelha as subpastas de VST2 (`Steinberg\VSTPlugins`). VST3 é
  sempre agrupado por fabricante (fixo).

- [ ] **3C.1 Ler a organização** (P): `get_browser_organization` junta coleções (nome,
  cor, visível, itens), rótulos de busca salva, uso (`use_count` + sets da fase 5) e
  fantasmas. Funciona com o Live aberto (`Library.cfg` + banco em `mode=ro`, ou
  `Browser.colors` pela LOM).
- [ ] **3C.2 Experimento de escrita** (P), com o Live fechado e backup do banco +
  `Library.cfg`:
  - marcar 1 plugin numa coleção pelo banco;
  - renomear 1 coleção pelo XML;
  - abrir o Live e conferir na tela.
  - Se o Live desfizer ou reindexar: restaurar e registrar.
- [ ] **3C.3 `organize_plugins(plano)`** (M), só se o 3C.2 passar:
  - recebe um plano declarativo, por exemplo
    `{"Guitarra": ["AmpliTube 5", "TONEX", "Archetype*"], "Uso frequente": "top 8 por uso"}`;
  - mostra a **simulação** (o que entra e o que sai de cada coleção) e só aplica com OK;
  - aplica com o Live fechado, com backup;
  - também renomeia coleções, mostra ou oculta cores e limpa fantasmas.
- [ ] **3C.4 Rótulos inteligentes** (P): criar buscas salvas no `Library.cfg` copiando
  o formato do "Arturia". Ex.: "Neural DSP", "FabFilter", "Amp sims", "Só VST3". Pegam
  sozinhos o que for instalado depois.
- [ ] **3C.5 Pastas de VST2** (P): organizar a pasta custom de VST2 em subpastas por
  categoria, com manifesto e desfazer, no padrão do `mover-fora-do-scan.ps1`, seguido
  de rescan (3B.1).
- [ ] **3C.6 Ocultar plugin sem mover arquivo** (P, investigar): testar
  `plugins.enabled = 0` com backup. Se o Live ignorar, seguir movendo para fora do scan.

**Janela de manutenção:** como prefs (3B.4), coleções e rótulos só mudam com o Live
fechado, o ideal é juntar tudo:
1. planejar e mostrar a simulação;
2. fechar o Live uma vez;
3. aplicar prefs, coleções, rótulos e `.appc`, com backup de tudo;
4. reabrir com o relatório do rescan.

Isso vira a ferramenta `maintenance_window(plano)` depois que as peças existirem.

### Fase 4: Fluxo de guitarrista e backing tracks

- [ ] **4.1 `prepare_recording`** (M)
  - Arma **só** a faixa de áudio alvo e desarma as outras, incluindo a faixa MIDI com
    auto-arm (D8).
  - Ajusta a entrada (Ext. In 1 ou 2 da SSL), o monitoramento e opcionalmente
    count-in/metrônomo. Devolve um relatório do que mudou e `restore_recording_setup`.
- [ ] **4.2 Take lanes** (M): listar e criar take lanes para comping, se a LOM do 12.2
  expuser (`Track.take_lanes`; conferir no 0.4).
- [ ] **4.3 `import_midi_file`** (M)
  - Encapsula a receita do Numb: lê o `.mid` com `mido` no servidor, cria uma faixa por
    parte e manda as notas num batch.
  - Mapa GM→EZdrummer opcional (35→36, descartar 69/70), normalização de velocity
    (acento nos tempos) e acréscimo opcional de quinta em power chords.
  - Fecha a dor D9.
- [ ] **4.4 Backing track a partir de cifra** (G, opcional)
  - Estrutura (intro, verso, refrão…) + progressão → bateria (mapa EZdrummer), baixo
    e teclas, com os instrumentos que ele usa.
  - Avaliar portar os geradores do wstierhout (`generators*.py`, MIT) em vez de
    escrever do zero.

### Fase 5: Projetos offline (.als)

- [ ] **5.1 Leitor de `.als`** (M): gzip + XML. Faixas, tempo, plugins usados (nome,
  VST2/VST3, fabricante) e samples referenciados. Avaliar portar `_als_parse.py` do
  wstierhout (MIT).
- [ ] **5.2 Relatório de plugins faltando** (P)
  - Cruzar 5.1 com 3.5: quais sets em `Documents\Vallak`, `Backing-tracks` e `Projetos`
    abrem com plugin faltando e qual substituto existe (ex.: EZbass VST2→VST3).
  - Substitui o `uso-plugins-sets.ps1` (D10).

### Fase 6: Qualidade e tokens

- [ ] **6.1** Conferir no 1.5.0 os bugs #134 a #138 e corrigir os que restarem, com teste.
- [ ] **6.2** Saídas compactas por padrão (#130), com `verbose=true` opcional. Medir o
  tamanho do `get_session_snapshot` num set real dele e reduzir.
- [ ] **6.3** README curto em pt-BR para o uso dele + `CHANGELOG.md`.

### Fase 7: Migração (decisão dele)

- [ ] **7.1** Checklist de paridade: as ferramentas que ele usa (fase 2) funcionam no
  fork, testadas no Live.
- [ ] **7.2** Propor trocar o MCP diário para o fork, mantendo o 1.8.1 instalado como
  reserva por algumas semanas.
- [ ] **7.3** Atualizar a skill `ableton-live` (`abletonmcp.md`, tabela de limitações)
  e a memória.

### Fase 8: Terminal dentro do Live (pedido dele em 01/12/2026)

O Remote Script não desenha interface, então o caminho é um device **Max for Live**:
`jweb` (Chromium do Max 9.0.7 que vem com o Live, Chrome 122) + **xterm.js 5.5.0** +
websocket local + **ConPTY** (pywinpty) rodando PowerShell ou `claude` na pasta do repo.

- [x] **8.0** Spike (`spikes/terminal/`, branch `fase-spike-terminal`), testado no Live real em
  01/12. Resultado no Diário. Decisão: **viável**, com o terminal no painel em modo
  `rendermode` **onscreen** (1) ou em janela flutuante; **nunca offscreen no painel**.
- [x] **8.1** Pedido dele (01/12): "assim que eu abrir o Live já vem com um terminal global com a
  sessão do claude" e, depois, "não deu pra colocar dentro do Live?" → **dentro do Live, com plano B**.
  Código em `tools/claude_no_live/` (testes em `tests/test_claude_no_live.py`), instalado em
  `%LOCALAPPDATA%/ableton-mcp-jj/terminal/` (`app/`, `venv/` Python 3.12 com aiohttp 3.14.5 e
  pywinpty 3.1.2, `config.json`, `secret.txt`, `mcp-live.json`, `prompt-live.md`, `companion.log`).
  - **`companion.py`** (atalho `Startup\Claude no Live.lnk`, `pythonw`, recusa rodar elevado):
    guarda **uma** sessão do Claude num ConPTY (`powershell -NoExit` + `claude
    --dangerously-skip-permissions --remote-control "Claude no Live" -n "Claude no Live"`
    + `--mcp-config` do AbletonMCP-dev + `--append-system-prompt-file`, em `C:\WINDOWS\system32`,
    sem elevação) e a serve em 127.0.0.1:9879 para várias telas, com buffer de 400 mil caracteres
    reenviado a quem conecta. A sessão começa quando o Live abre e sobrevive a troca de set e a
    fechar o Live.
  - **Device `User Library\Claude no Live\Claude no Live.amxd`** (`device.py`), no Main do template
    "Padrão - Piano e Guitarra" (salvo em 01/12; backup em
    `%LOCALAPPDATA%/ableton-mcp-jj/backups/template-20261201-144404`): lê o segredo com `[text]`,
    monta as URLs com `sprintf`; painel com o status (jweb `view=status`, cuja conexão = "o device
    está no set") e os botões "Abrir terminal" e "Reconectar"; abre sozinho (loadbang → deferlow) a
    janela flutuante "Claude no Live" (janela do próprio Live, jweb onscreen). O companheiro
    posiciona a janela (lembrada por tela) e manda o tamanho em unidades lógicas para a página, que
    devolve `termsize w h` ao patch (`prepend presentation_rect 0 0`). Não existe atributo de
    "acompanhar a janela" no Max 9.
  - **No lugar do painel Lessons (Help → Built-In Lessons)**, a pedido dele ("dentro do Live",
    "lá no Help"): o Live não deixa criar painel, mas a Ajuda reserva uma faixa à direita (o arranjo
    encolhe). A janela do device abre **sem título** (`window notitle`, `nogrow`) e o companheiro a
    põe exatamente em cima do painel. O painel é achado numa captura da janela do Live
    (`PrintWindow` com `PW_RENDERFULLCONTENT`, ~60 ms, mostra o Live mesmo por baixo do terminal):
    assinatura = as faixas de separação entre painéis (cor uniforme, 15–20 px); a borda clara só
    existe no painel com foco e desloca as bordas ~5 px (tolerância 8). Procura a cada 5 s e depois
    de um clique no Live (≥ 1 s entre capturas). Sem o painel: volta à faixa de 32% à direita.
    `IsLessonViewVisible`/`LessonViewWidth` ficam nas preferências (globais): aberto uma vez, volta
    aberto; largura alargada para 541 (1218 px na TV) arrastando a divisória.
  - Botão **Terminal** (liga/desliga) no device: desligar **esconde** a janela pelo companheiro
    (página de status recebe `terminal 0/1` via `window.max.bindInlet` e avisa pelo websocket).
    `pcontrol close` não serve: destrói o navegador do jweb e a janela volta preta.
  - **Plano B** (`attach.py`, no Windows Terminal): quando o título do Live está estável há 6 s e
    nenhum device está conectado, abre um WT "Claude no Live" que só **mostra** a mesma sessão
    (console em modo cru, VT); fecha quando um device conecta; se ele fechar o plano B, não reabre
    no mesmo set. Por cima do Live só enquanto o Live está ativo.
  - Segurança: segredo por instalação no perfil dele (outras contas e serviços do PC não acessam),
    Host conferido, Origin conferido (cliente nativo sem Origin), `frame-ancestors 'none'`, segredo
    nunca gravado no `.als`.
- [ ] **8.2** Conferir com a SSL ligada se o aviso periódico do device (`metro` → `maxurl`
  `/presence`) chega. Com o áudio desligado ele não chegou (o plano B abriu 6 s depois de o device
  sumir, sem a margem do ping); a conexão do painel cobriu sozinha.
- [ ] **8.3** Uma conversa real controlando o Live pela janela do device (no teste só foram digitados
  "b x" e apagados: chegaram ao Claude e o Live não reagiu).
- [x] **8.4** ~~Encolher a janela do Live~~: resolvido melhor pelo painel Lessons (o próprio Live
  abre espaço; nada coberto).

---

## 4. Ordem sugerida e marcos

| Marco | Itens | O que ele ganha |
|---|---|---|
| M1 | 0.1 → 0.5 | Fork rodando ao lado do 1.8.1, sem risco, e a tabela do que a LOM do 12.2 permite |
| M2 | 1.1, 1.2, 1.3, 1.5 | LUFS/true peak da mix, comparação com referência e teste de som sem ouvir, pelo Claude |
| M3 | 2.1, 2.3, 2.4, 3.1, 3.3, 3B.1, 3B.3, 3B.4a | Batch, undo, medidores, device na posição certa, presets onde der, rescan com relatório, Configure sem tela e leitura das preferências |
| M4 | 3.5, 3B.4b–c, 3C.1–3C.4, 4.1, 4.3 | Inventário, escrita de preferências, organizar coleções e rótulos pelo MCP, gravar guitarra com segurança, importar MIDI |
| M5 | 1.4, 2.2, 2.5–2.11, 3.2, 3B.2, 3C.5, 3C.6, janela de manutenção, 4.2, 5.1, 5.2, 6.1–6.3 | Paridade com o 1.8.1, manutenção em lote e projetos offline |
| M6 | 7.1–7.3 | Troca do MCP diário |
| Opcional | 1.6, 4.4 | Loopback WASAPI e backing track a partir de cifra |

---

## 5. Resultados da sonda da LOM (Live 12.2.2), rodada em 30/11/2026

Rodada pelo `lom_check_apis` no Live real, com o fork no slot 5 (porta 9878). Das APIs
verificadas, **46 existem e 3 faltam**. Resultado bruto no scratchpad da sessão
(`sonda/lom_check_apis.json`).

| API | Existe? | Observação |
|---|---|---|
| `Song.move_device(device, target, position)` | ✅ | 3.3 (device na posição) viável |
| `Track.View.device_insert_mode` | ✅ | alternativa: inserir relativo à seleção |
| `Track.delete_device(index)` | ✅ | 2.7 |
| `Track.create_midi_clip(start, length)` (Arrangement) | ✅ | 2.8: criar clip em posição |
| `Track.create_audio_clip(path, pos)` / `ClipSlot.create_audio_clip(path)` | ✅ | importar áudio |
| `Track.duplicate_clip_to_arrangement` / `Track.delete_clip` | ✅ | 2.8 |
| `Track.take_lanes` | ✅ | 4.2 viável |
| `PluginDevice.presets` / `selected_preset_index` | ✅ | **Piano V3 (VST3): lista com 1 item só.** Trocar preset de VST3 Arturia pela API não serve; testar VST2 e outros (3.1) |
| `Browser.colors` / `preview_item` / `stop_preview` | ✅ | 3C.1 pela LOM; prévia de som |
| `Clip.automation_envelope` / `clear_envelope` | ✅ | 2.9 |
| `Clip.apply_note_modifications` | ✅ | |
| `Song.capture_midi` / `tap_tempo` / `capture_and_insert_scene` | ✅ | 2.5 |
| `Song.undo` / `redo` / `can_undo` / `can_redo` | ✅ | 2.3 |
| `Song.create_return_track` / `delete_return_track` | ✅ | 2.6 |
| `Song.re_enable_automation` / `set_or_delete_cue` | ✅ | |
| **Captura (1.1):** `ClipSlot.fire(record_length, launch_quantization, force_legato)` | ✅ | o nome do parâmetro é **`launch_quantization` (int)**, não `launch_quantized` |
| **Captura:** `Song.trigger_session_record(record_length)` | ✅ | plano B do 1.1 |
| **Captura:** `Song.start_time`, `back_to_arranger`, `record_mode`, `count_in_duration` (0 = None, 1 = 1 bar, 2 = 2, 3 = 4) | ✅ | |
| **Captura:** `Clip.file_path` / `sample_length` / `is_recording`, `ClipSlot.is_recording` | ✅ | |
| **Captura:** `ClipSlot.will_record_on_start` | ✅ | **cuidado:** é False em todo slot parado, mesmo em faixa armada; só fica True depois do `fire`, enquanto espera para gravar (teste real de 30/11) |
| **Captura:** `Song.session_record` | ✅ | o Live o **acende sozinho** quando o slot disparado começa a gravar, depois do count-in (não no `fire`) |
| **Captura:** entrada "Resampling" em `available_input_routing_types` | ✅ | nomes: Resampling, faixas, Main, No Input |
| `Application.open_dialog_count` / `press_current_dialog_button` | ✅ | **novo:** detectar e fechar o diálogo modal que trava o MCP (aviso de demo etc.). Virar item |
| `Track.insert_device` | ❌ | só no 12.3+ |
| `Song.is_modified` | ❌ | o 3B.1 não sabe se o set está salvo; perguntar a ele |
| `RackDevice.insert_chain` | ❌ | |

**Fumaça (0.5), só leitura:**
- `get_session_info` (2 faixas, 2 retornos), `get_tracks_overview`, `get_device_chain`
  (Archetype Cory Wong, Tuner), `get_mixer_state(master)` e `get_transport`: ok,
  com ~300 ms por comando.
- `search_browser` achou **EZdrummer 3** e **Archetype Gojira** na categoria plugins
  (~1,5 s). Fecha a dor D6.

---|---|---|
| `Song.move_device` | ? | |
| `Track.delete_device` | ? | |
| `Track.create_midi_clip` (Arrangement) | ? | |
| `Track.take_lanes` | ? | |
| `PluginDevice.presets` / `selected_preset_index` | ? | testar por plugin (3.1) |
| `Browser.colors` | ? | |
| `Browser.preview_item` | ? | |
| `Clip.automation_envelope` | ? | |
| `Song.capture_midi` / `tap_tempo` / `undo` | ? | |

---

## 6. Decisões em aberto (do Jerson)

1. **Objetivo final:** o fork vai **substituir** o 1.8.1 (fase 7) ou só **complementar**
   (fases 1, 3, 4 e 5)? Recomendação: complementar até o M4 e decidir depois.
2. **Telemetria/dataset:** remover por completo (0.2)? Recomendação: sim.
3. **Atualizar o Live para 12.3+?** Abre APIs novas (ex.: inserir device por nome).
   Não é necessário para os marcos M1 a M4.
4. **Fluxo git:** branch por fase com commit sob aprovação, como na regra 1?

---

## 7. Diário

- 30/11/2026: fork criado (`b13266a`), plano escrito, base de testes 346 ✓ / 2 pulados.
- 30/11/2026: ele disse "pode começar" com execução em vários agentes. Adotadas as
  recomendações da seção 6:
  - complementar o 1.8.1 (setup diário intocado);
  - remover a telemetria;
  - branch por fase, sem commit até ele aprovar.
- **Onda 1**, em paralelo, cada agente de código no seu worktree
  (`~/projetos/ableton-mcp-wt/<nome>`):
  - `fundacao` (0.1 + 0.2 + 0.3, branch `fase-0-fundacao`);
  - `sonda-lom` (0.4, `fase-0-sonda-lom`);
  - `prefs-leitor` (3B.4a, `fase-3b-prefs-leitor`);
  - `browser-leitor` (3C.1 + 3.5, `fase-3c-browser-leitor`);
  - pesquisas sem código: spike do `.appc` (3B.3) e desenho da captura (1.1).
- Integração: aplicar na ordem fundacao → sonda → prefs → browser, testes verdes,
  depois pedir aprovação de commit. Os testes no Live real (0.5, sonda) ficam para
  quando ele estiver com o Live aberto.
- 30/11/2026: **onda 1 integrada** no worktree `integracao` (branch `integracao-onda-1`),
  **sem commit**. 579 ✓ / 2 pulados. 64 ferramentas MCP.
  - Ordem aplicada: fundacao → sonda → browser → prefs. Único conflito: as linhas de
    registro no `server.py` (mantidas as duas).
  - Ajustes do integrador:
    - teste com contagem fixa de ferramentas removido;
    - **0.6 feito**: `SO_EXCLUSIVEADDRUSE` no Windows, com teste;
    - `SCRIPT_VERSION` / `EXPECTED_REMOTE_SCRIPT_VERSION` = `1.9.0+jj.1`.
  - Conferido com os arquivos reais (só leitura):
    - `get_live_preferences("ExclusiveArm")` → true;
    - `get_browser_organization` → 7 coleções, "Uso frequente" com 18 (5 fantasmas);
    - `search_arturia_presets(piano, cristalino)` → 143.
  - Correções na skill: código do tipo plugin é `'plug'`; ABPL2 não está em "Uso
    frequente"; 79 fantasmas no total.
  - Estado dos itens: 0.1, 0.2, 0.3 e 0.6 prontos. 0.4 pronto no código, falta rodar no
    Live. 3B.4a, 3C.1 (+3.4) e 3.5 prontos. Spike 3B.3 viável. Desenho 1.1 pronto.
  - Pendente: aprovação do commit, instalação do `AbletonMCP_JJ` (aprovação), 0.5 e
    a sonda no Live real com ele.
- 30/11/2026, **testes com o Live**:
  - Fork instalado em `Remote Scripts\AbletonMCP_JJ`; a pasta `AbletonMCP` ficou com os
    mesmos hashes.
  - Ele escolheu o JJ no slot 4, onde estava o 1.8.1. Corrigido pela tela, com
    permissão: AbletonMCP no slot 4 e AbletonMCP_JJ no slot 5 (o slot 1 guarda as portas
    antigas do Launchkey). `doctor` ok; 9877 e 9878 respondendo.
  - MCP `AbletonMCP-dev` registrado em escopo local da pasta do repo.
  - **3B.4b e 3C.2 PASSARAM**, com o Live fechado e backup em
    `%LOCALAPPDATA%\ableton-mcp-jj\backups\experimento-20261130-120201`:
    - `AutoAssignTrackColor` true→false (1 byte) apareceu Off nas Settings;
    - "FX" renomeada para "FX (teste MCP)" pelo `Library.cfg`;
    - Acid V entrou em Synths pelo `Live-files` db.
    - O Live abriu sem zerar nada (Launchkey slot 2, ASIO da SSL na lista).
  - O "audio engine is off" daquela hora era a SSL 2+ desconectada, sem relação com o teste.
  - Sonda e fumaça: ver a seção 5.
  - **Pendente:** desfazer as 3 mudanças de teste (ou ele mantém o Acid V); commit e
    instalação da onda 2 (`integracao-onda-2`: batch/undo + configure_plugin, 709 ✓,
    script `1.9.0+jj.2`).
- 30/11/2026, **onda 3 integrada**: `main` = `45d870d`, no GitHub, 914 ✓ / 2 pulados.
  Script `1.9.0+jj.3` instalado, mas só entra quando o Live reabrir.
  - **1.1 captura** (`capture_audio`, `analyze_mix`, `compare_to_reference`): falta o
    teste no Live, que precisa da SSL.
  - **3.3** `move_device` / `position` / `delete_device`: com checagem imediata na mesma
    chamada, para o lote parar limpo.
  - **2.1** lote num tick só (correção do teste real).
  - **3C.3/3C.4** `organize_plugins` e rótulos: aplicar só com o Live e o Ableton Index
    fechados, depois de ele escolher o spec.
  - Integração: um conflito de texto (`integration_tools`) e um de lógica (testes do
    device × lote novo), corrigido pelo agente do device. O lote é recusado durante a
    captura, porque conta como escrita.
- 30/11/2026, **testes no Live com o jj.3** (sem SSL):
  - Reabertura: o "Save changes?" foi respondido "No" com a aprovação dele; o OK do
    aviso "Audio is disabled" ficou em (1920,1114).
  - Lote com 1 undo: OK. `move_device` / `position`: OK. `delete_device` bloqueado: OK.
  - **Dica:** `search_browser` com nome de device nativo ("Tuner") estoura `time_limit` na
    busca profunda. Com `max_depth: 1` acha na hora (`query:AudioFx#Tuner`).
  - Falta: captura/`analyze_mix` (precisa da SSL) e `organize_plugins` (precisa da regra dele).
- 30/11/2026, **coleções aplicadas** com a escolha dele:
  - "Uso frequente" = os 8 do esquema; SChord → Teclas & Orquestra; fantasmas limpos;
  - rótulos Neural DSP, IK Multimedia, FabFilter e Native Instruments.
  - **Descoberta:** o `organize_plugins` só gravava o banco, e o Live **desfez as remoções
    ao abrir**.
    - A fonte de verdade das coleções dos plugins são os
      `User Library/Ableton Folder Info/12/<uuid>.xmp` (`ablFR:deviceId` + `ablFR:colors`).
    - Os rótulos (`Library.cfg`) persistiram.
  - Corrigido à mão com `xmp_colecoes.py` (`.xmp` + banco, com backup em
    `%LOCALAPPDATA%/ableton-mcp-jj/backups/xmp-colecoes-20261130-132138`). Conferido na
    tela depois de reabrir.
  - Correção no código: worktree `organizar-xmp` (branch `fase-3c-xmp`).
- 30/11/2026: `organize_plugins` passou a gravar os `.xmp` (merge `e3a5add`, 928 ✓). Falta o primeiro uso real dessa versão. Sobraram 5 `.xmp` de fantasmas [1], inofensivos.
- 30/11/2026, **captura testada no Live real com a SSL** (branch `fix/captura-will-record`, jj.4 → jj.6, 933 ✓):
  - Set de teste: o "Untitled" do template + faixa "Calibracao" com um WAV gerado (seno de 1 kHz
    a −20 dBFS + ruído rosa, 48 kHz). O warp automático do Live esticava o arquivo: desligado
    com `set_clip_audio` do 1.8.1 antes de copiar para o Arrangement.
  - **3 bugs achados e corrigidos** (cada um com teste que falha sem a correção):
    1. `slot_not_ready` (jj.4): a pré-condição `will_record_on_start` recusava toda captura;
       no 12.2.2 ela é False em qualquer slot parado.
    2. `user_started_recording` falso (jj.5): com count-in de 1 compasso, o Live acende o
       Session Record quando a gravação começa, depois da "linha de base". Agora só o Record
       do Arrangement aborta. De quebra: take que termina cedo com o transporte rodando não
       sai mais como `done` (decide pelos quadros).
    3. Cursor fora do lugar (jj.6): `is_playing` vira False na hora, mas o motor de áudio
       ainda anda alguns buffers (16,0 → 16,0427 / 16,0853). A desmontagem espera o cursor
       parar e restaura o valor exato.
  - **Aceitação:**
    - A1 ✅ 8 s (16 batidas) → 384.000 quadros, 24 bits; snapshot e transporte **iguais**
      antes e depois.
    - A2 ✅ ΔLUFS 0,00, ΔTP 0,00, atraso **0 amostras**; o miolo é **bit a bit igual** ao
      original, com o Limiter ligado ou não. As bordas diferem só pelos fades de 4 ms do clip
      no Arrangement.
    - A3 parcial: aviso `master_chain` ok; não forçamos o Limiter (seria alto).
    - A4 ✅ `cancel_capture` no meio e servidor MCP morto no meio: o Live termina ou
      cancela sozinho e o set fica igual. Parar à mão, metrônomo, apagar a temporária e
      apertar Record ficaram só nos testes automáticos.
    - A5 ✅ set não salvo grava em `Live Recordings\<data> Temp Project`, com o aviso
      `unsaved_set`.
    - E6 (auto-arm do Launchkey) não testado: teclado desligado.
  - `analyze_mix` ✅ (−18,83 LUFS, aviso de 4,8 LU abaixo de −14; espectro coerente).
    `compare_to_reference` ✅ (deltas zero contra o próprio original).
  - **Fatos do Live descobertos:**
    - Sem a SSL na abertura, o Live grava **"No Device"** no ASIO (`SetToNoDevice = true`)
      e, ao religar a interface, não volta sozinho: escolher de novo em Settings → Audio.
    - Faixa de áudio nova nasce com monitor **Off** neste setup.
    - Ao fechar um set não salvo que gravou algo, aparece um 2º diálogo, "delete the
      temporary files": respondido **Leave in Place**. Sobraram ~17 MB de WAVs de teste em
      3 pastas `2026-11-30 15xxxx Temp Project`.

- 01/12/2026, **spike do terminal no Live** (fase 8.0, worktree `spike-terminal`):
  - Montagem: `spikes/terminal/server.py` (aiohttp + pywinpty, porta 9879), página xterm.js,
    `make_device.py` gera o `Terminal Spike.amxd` (efeito de áudio que só repassa o som) com
    2 `jweb` no painel (offscreen e onscreen) e 2 botões de janela flutuante (idem). Ferramentas
    de teste: `keytest.py` (SendInput com scan code real), `watch_live.py` (estado do Live pela
    9878) e `report.py` (cruza as duas coisas).
  - Live aberto pelo Explorer (sem elevação), set Untitled do template, device no Main, sem a
    SSL. Tempo mudado para 121 antes, para um Ctrl+Z vazado só desfazer o tempo.
  - **Resultado (15 teclas: letras, Enter, Backspace, Esc, Ctrl+C/V/Z, espaço, Tab, setas):**

    | Lugar | Chegaram à página | O Live reagiu | Ctrl+V |
    |---|---|---|---|
    | Painel, offscreen | **nenhuma** | **todas** ("a" = modo automação, "b" = desenho, espaço = play, Tab = Session, Ctrl+Z = desfez o tempo, Ctrl+C/V = **duplicou o device**) | — |
    | Painel, onscreen | 15/15 | nenhuma | cola |
    | Janela flutuante, offscreen | 15/15 | nenhuma | `^V` cru (Ctrl+Shift+V cola) |
    | Janela flutuante, onscreen | 15/15 | nenhuma | cola |

  - O relato do fórum (offscreen segura quase tudo e só vaza o espaço) **não** se confirmou
    aqui: no painel offscreen a página nem recebe o foco.
  - A janela flutuante é do **próprio processo do Live** (classe JUCE), não de um Max separado.
  - `claude` no modo PTY: a tela (cores, negrito, link, seleção) aparece certa no `jweb`;
    setas mudam a opção e Esc cancela. Só a tela de confiança da pasta foi usada (cancelada).
  - Efeitos no set desfeitos na hora (undo do device duplicado, desenho/automação desligados,
    view e transporte de volta); Live fechado **sem salvar**. `Log.txt` sem erro.
  - Achado de segurança: esta sessão do Claude roda elevada; o servidor herdou isso no 1º
    teste (PowerShell "Administrador"). Agora ele recusa rodar elevado e sobe pelo
    `iniciar-servidor.cmd` aberto via Explorer.
- 01/12/2026, **"Claude no Live" instalado** (fase 8.1, mesmo worktree, sem commit):
  - `tools/terminal_companion.py install --start`: atalho em `Startup`, programa rodando como o
    usuário comum (pythonw do `C:\Python314`). 941 testes ✓ (8 novos).
  - Teste com uma janela de teste no lugar do Live: por cima com o "Live" ativo; atrás de um
    programa comum e de um elevado (depois da correção: a UIPI recusava o encaixe logo abaixo da
    janela elevada, e o terminal ficava na frente dela; agora vai para o fundo); "Live" fechado →
    terminal fica; reaberto → reaproveitado; companheiro reiniciado → reaproveita.
  - Teste com o Live real (sem a SSL): terminal aberto em 0,6 s, ainda no aviso de áudio, à direita
    ([2611, 0, 1229, 2052] na TV 4K) e por cima; Live fechado sem mudanças → terminal ficou.
  - Na TV 4K com o Live em tela cheia, os 32% da direita cobrem os cabeçalhos das faixas e o mixer:
    ele pode arrastar/redimensionar uma vez (fica lembrado por tela). Opção futura: encolher a janela
    do Live para dividir a tela em vez de sobrepor.
  - O device de teste do spike foi para a Lixeira (o código continua em `spikes/terminal/`).
- 01/12/2026, **"Claude no Live" dentro do Live, com plano B** (fase 8.1, mesmo worktree, sem commit):
  - Instalado (`companion.py install --start`), 955 testes ✓ (22 novos). Proteções conferidas no
    servidor real: sem segredo, segredo errado, host falso, iframe e origem falsa → 403.
  - Live aberto sem o device no template → sessão aberta junto (pid novo) → plano B em 29 s (6 s
    depois de o set carregar), mesma tela do Claude. Device carregado no Main pelo MCP → painel
    "sessão ativa", janela flutuante aberta sozinha e encaixada, **mesma sessão** (mesmo link do
    remote-control), plano B fechado sozinho. "b", espaço e "x" chegaram ao prompt; o Live não reagiu.
  - Template salvo com o device: File → Save Live Set As Default Set… (em 4K: File em (45,139), item
    em (252,844)) gravou `Untitled.als`; renomeado no browser para "Padrão - Piano e Guitarra.als"
    (o original foi antes para o backup). Conferido: mesmas faixas, devices e tempo, + o device.
    Na reabertura o Log confirmou `TryToLoadTemplate … Padrão - Piano e Guitarra.als`.
  - Reaberto o Live: device e janela vieram sozinhos, com a **conversa de antes** (a sessão ficou viva
    com o Live fechado). Troca para o set de fábrica (sem device) → plano B em 6 s; volta ao template
    → plano B fechou e a janela do device voltou.
  - Armadilha: `Get-Process … .CloseMainWindow()` pegou a **janela flutuante do device** como janela
    principal do Live e fechou só ela. Fechar o Live mandando WM_CLOSE à janela de classe
    `Ableton Live Window Class` com título "… - Ableton Live 12 Suite". Fechar a janela do device
    não derruba a página (o painel seguiu "1 tela aberta").
- 01/12/2026, **terminal no lugar do painel Lessons** (8.1, sem commit, 960 testes ✓):
  - Ele mostrou a Arrangement e pediu o terminal "dentro do Live", "lá no Help". O painel da Ajuda
    não roda página (lições são `.txt` + `.png`), mas reserva a faixa da direita: o terminal fica em
    cima dele, sem título, e o arranjo e os cabeçalhos das faixas continuam todos visíveis.
  - 1ª detecção usava a borda clara e falhou 5 s depois: ela é só o **foco**. A versão final usa as
    faixas de separação; conferida em capturas com e sem foco ((3201,209,631,1783) e (3206,211,621,1779)).
  - Divisória arrastada de 3187 para 2590 → painel em [2600,253,1218,1777]; o companheiro seguiu
    sozinho ao soltar o mouse. Live fechado → `LessonViewWidth` 541; reaberto → tudo no lugar.
  - "b", espaço, "x" na janela sem título: chegaram ao Claude; o Live não reagiu.
  - Botão Terminal: 1ª versão (`pcontrol close`) voltava preta; corrigido escondendo pelo companheiro.
    Desligado mostra o painel Lessons de verdade; ligado volta com a conversa.
  - Como abrir a Ajuda pela tela (4K): Help em (804,139) → Built-In Lessons em (924,187).
- 01/12/2026, **fechar e atalho** (pedido dele: "e se eu quiser fechar?" → "pode fazer os dois"; 970 testes ✓):
  - O terminal começa **abaixo da barra "Live 12 Lessons"** (`find_content_top`: 1ª faixa de ≥ 12 linhas
    da mesma cor no topo do painel; linha 248 nas duas capturas), então o X da Ajuda fica clicável.
    Clicar no X fecha a Ajuda e o terminal some junto (`lessons_decision`: painel visto e depois
    ausente em 2 buscas = ele fechou; botão Terminal desliga; o painel do device mostra "Ajuda fechada").
  - **Ctrl+Alt+C** (registrado só enquanto o Live ou o plano B está na frente, `RegisterHotKey` numa
    thread própria) liga/desliga; se a Ajuda estiver fechada, reabre pelo **menu nativo do Live**
    (`GetMenu` → Help → item "Built-In Lessons" → `WM_COMMAND`, sem foco nem teclas; Alt+H/Enter
    fica de reserva). Testado no Live dele aberto (set "Untitled*" dele intocado): esconder/mostrar,
    fechar pelo X, reabrir em 0,3 s.
  - O botão Terminal do device acompanha (status → `window.max.outlet("terminalstate")` →
    `prepend set`); os botões viraram parâmetros ocultos (`parameter_invisible` 2: sem automação,
    sem undo, não salvos no set).
  - **Corrigido:** a janela do device (opção `float` do Max) ficava sempre no topo, por cima de
    qualquer programa. Agora o companheiro a prende à janela principal do Live (GWLP_HWNDPARENT) e
    tira o topmost quando outro programa está ativo.
  - Descoberto: o Live recarregou o device do set aberto sozinho quando o `.amxd` mudou no disco.
- 01/12/2026: barra de rolagem do terminal escondida (`scrollbar-width: none` + `::-webkit-scrollbar`
  no `.xterm-viewport`; a roda do mouse continua rolando). Aplicado sem reiniciar a sessão: copiado o
  `index.html` para `app/web/` e recarregada a página pelo botão Reconectar do device.
- 01/12/2026: **skill `ableton-live` pré-carregada** na sessão (pedido dele). O CLI não tem opção de
  pré-carregar skill; em vez de abrir a sessão com `/ableton-live` (gastaria um turno a cada Live), o
  companheiro monta `session-prompt.md` antes de cada sessão nova: `prompt-live.md` + o `SKILL.md` atual
  (sem o cabeçalho, com "Base directory for this skill: …") e passa por `--append-system-prompt-file`.
  Atualizar a skill vale para a próxima sessão. `preload_skill` no `config.json` ("" desliga). 39 testes ✓.
- 01/12/2026: **mensagens do MCP** (pedido dele: ver o que o fork está fazendo). Remote Script
  **1.9.0+jj.8**: cada comando escreve uma linha curta em pt-BR na barra de status do Live
  ("◆ Claude: carregando EZdrummer 3 na faixa 3-MIDI") e manda a mesma linha por UDP ao companheiro
  (segredo e porta lidos do `secret.txt`; sem companheiro instalado, nada é enviado). O companheiro
  (`McpStatusProtocol`, só 127.0.0.1, datagrama assinado) pinta a linha numa **faixa colorida embaixo
  do terminal**. Barra de status e faixa vistas funcionando no Live em 01/12 (montagem da bateria
  AC/DC: lote de 377 notas, 7 clips, 10 marcadores em 16 ms).
- 01/12/2026: **camadas da janela do device.** Com o Live na frente, a janela continuava *topmost*
  (o companheiro só tirava a flag quando outro programa estava ativo), e a janela do EZdrummer 3 abria
  por baixo do terminal. Agora a flag sai sempre (`device_slot_below`): a janela já pertence à janela
  principal do Live, então fica acima dele, e entre ela e as janelas de plugin vale a que foi clicada
  por último. Testado em tempo real no Live (flag tirada, o Max não a recolocou em 8 s). Falta
  reinstalar o companheiro (`install --start` fora da árvore da sessão, depois `/resume`).
- 17/12/2026: **terminal sumia ao minimizar o Live** (relato dele). Com o Live minimizado, o Windows
  informa a janela com ~160×28 px; a captura não achava o painel Lessons, duas leituras seguidas viravam
  "Ajuda fechada" e o companheiro desligava o terminal (`device_visible = False`). Ao restaurar, o painel
  voltava, mas o terminal continuava desligado até Ctrl+Alt+C (log de 17/12, 16:53 e 18:02). Corrigido:
  com o Live minimizado (`IsIconic`) o companheiro não procura o painel nem mexe na janela do device
  (o Windows esconde e mostra as janelas que pertencem ao Live); ao restaurar, espera 1 s
  (`LESSON_RESTORE_GRACE`) para o Live redesenhar; captura que não diz nada (pequena demais ou de uma cor
  só, como a tela preta do acesso remoto) não conta como Ajuda fechada (`capture_readable`). Fechar a
  Ajuda pelo X continua desligando o terminal. 3 testes novos (um simula minimizar e voltar com o
  `tick` real e falha no código antigo); 1029 ✓ / 2 pulados. Companheiro reinstalado em 17/12 (a
  correção das camadas de 01/12 já estava instalada).
