# Desenho técnico: captura por resample (item 1.1)

- Data: 30/11/2026. Base: fork em `b13266a` (Remote Script 1.9.0, pacote 1.5.0).
- Escopo: capturar o que o Live 12.2.2 toca, no Windows com ASIO (SSL 2+), gravando a
  saída do Master dentro do Live numa faixa temporária com entrada *Resampling*, e
  entregar um WAV para o `MCP_Server/ears` medir loudness (LUFS, true peak, LRA).
- Pesquisa sem código. Nenhum repositório foi alterado. O Live não foi aberto.
- Fontes lidas:
  - `AbletonMCP_Remote_Script/__init__.py`: dispatch, `DeferredOperation`,
    `_transaction`, `_create_owned`, `_cmd_edit_structure`, `_cmd_set_track_routing`,
    política de segurança;
  - `MCP_Server/audio.py`, `MCP_Server/ears/*` e `MCP_Server/server.py`;
  - PR #143 (`gh pr view/diff 143`), mais os trechos de transporte, medidores,
    `back_to_arranger` e o mapa da LOM (`docs/api-coverage.md`) do PR #155;
  - skill `ableton-live`: `abletonmcp.md`, `mix-e-master.md` e `projetos.md`;
  - manual do Live 12 (skill `ableton-live-manual`): Resampling, Recording,
    Count-in e "Where are the recorded samples";
  - listagem (só nomes) de `Documents\Ableton\Live Recordings` e de
    `Vallak\Numb Project\Samples\Recorded`, e trechos do `Log.txt` (taxa de
    amostragem e idioma).

---

## 0. Resumo da decisão

**Recomendação: gravar num slot de Session da faixa temporária, tocando o
Arrangement.** O Arrangement continua sendo a fonte do som. Só o destino da gravação
muda: em vez de ligar o botão de gravação do Arrangement (`record_mode`), disparamos
o slot vazio da faixa temporária com comprimento fixo
(`ClipSlot.fire(record_length=…)`).

O motivo principal: com `record_mode` ligado, o Live grava em **toda** faixa armada,
inclusive a faixa MIDI armada **implicitamente** pelo auto-arm do Launchkey (dor D8).
Também grava automação se o Automation Arm estiver ligado e respeita punch-in/out.
Com o slot de Session, só aquele slot grava. A proteção vem da estrutura, não depende
de desarmar tudo e torcer para nada rearmar no meio.

O PR #143 (Arrangement) serve como fonte de ideias e de testes, mas o núcleo precisa
ser reescrito para o modelo de dispatch do fork. Ele tem quatro problemas sérios:
- ignora o `implicit_arm`;
- usa `start_playing()`, que toca do marcador de início e não do
  `current_song_time` que ele acabou de definir;
- não desfaz o setup se algo falhar no meio;
- aperta "Back to Arrangement" sem perguntar.

---

## 1. Contexto e restrições

### 1.1 Como o fork executa comandos (o que o desenho precisa respeitar)
- O socket só **enfileira**. Os comandos rodam na thread principal do Live, dentro de
  `update_display()` → `_drain_commands()` (até 8 por tick).
- Um comando pode devolver `DeferredOperation`. Ela avança um passo por tick e pertence
  a **uma requisição com prazo** (`COMMAND_TIMEOUT = 10 s`). Se for de escrita, é
  **exclusiva**: enquanto não termina, nenhum outro comando é atendido.
- Por isso, uma gravação de 16 a 60 s **não pode** ser uma única `DeferredOperation`
  presa à requisição: estouraria o prazo e travaria o status e o cancelamento. A
  captura precisa ser um **job do Remote Script**, avançado pelo tick e independente de
  requisição (seção 4).
- Comandos de escrita recebem `begin_undo_step`/`end_undo_step` automaticamente. Na
  `DeferredOperation`, o `end_undo` só roda no `close()`.
- Escritas são verificadas um tick depois (`_transaction`), com rollback verificado. A
  criação de objetos usa `_create_owned`, que identifica o objeto novo pela diferença
  de identidade e o apaga se der erro. O desenho reaproveita esses dois mecanismos.
- Política de segurança (`safety.json`): apagar vem **desligado** por padrão. Apagar a
  faixa **que a própria captura criou** entra como limpeza de objeto próprio, como já
  faz o `_owned_track_cleanup` no rollback de `edit_structure`, e não como "delete".
  A captura exige as categorias `playback` e `structure` liberadas.

### 1.2 O que o `ears` espera
- `ears.load_audio` lê qualquer formato do libsndfile (WAV/AIFF, 16/24/32 bits, int ou
  float) e devolve float64 `(n, canais)`.
- Limites (`ears/audio.py`): arquivo ≤ 128 MiB, ≤ 120 s, ≤ **6.000.000 amostras**
  (quadros × canais), 8 a 192 kHz e ≤ 8 canais.
- **A 48 kHz estéreo, o teto prático é ~62,5 s** (3 milhões de quadros). Oito compassos
  a 120 BPM (16 s) cabem com folga. A música inteira (ex.: Numb, 85 compassos a
  110 BPM ≈ 185 s) **não cabe**: isso é decisão do 1.2 (seção 9).
- `measure()`: LUFS integrado (BS.1770-4), short-term máximo, LRA (só com ≥ 3 s), true
  peak 4x, pico de amostra, RMS e crest.
- `ears.analyze(path, bpm=…, beat_offset_s=…)`: o ritmo e a tonalidade usam a grade de
  tempo. A captura deve devolver o `bpm` e o deslocamento do primeiro tempo forte.

### 1.3 O setup do Jerson (o que muda o desenho)
- Live 12.2.2 Suite, interface em inglês (`Language.cfg = EN`), ASIO "Solid State Logic
  ASIO Driver", **48 kHz** (`Log.txt`: "Used SampleRate: 48000"), buffer 512.
- SSL 2+ só tem 2 saídas: Cue e Main saem pelo mesmo par. **Metrônomo e preview do
  browser vão parar no Main** e, portanto, no Resampling.
- **Limiter no Main** (True Peak, ceiling −1 dB) no template "Padrão - Piano e Guitarra".
  A captura mede depois do Limiter e do fader do Master. É o que a exportação entrega,
  mas precisa constar no relatório.
- Launchkey MK4 com **auto-arm**: a faixa MIDI selecionada fica armada implicitamente
  (`Track.implicit_arm`). O template padrão tem a faixa MIDI "Piano Cristalino"
  **armada**. Faixa de guitarra "Ext. In 1, monitor Auto, armada" é comum: deixada
  armada, o ruído ou a guitarra ao vivo entra no Master.
- `start_playback` toca a partir do **marcador de início**, não do
  `set_current_song_time` (nota da skill). `continue_playing` logo depois de mover o
  cursor às vezes retoma de onde parou.
- Dois Remote Scripts no mesmo Live: o 1.8.1 (porta 9877, uso diário) e o fork (9878).
  O fork não consegue bloquear o que o 1.8.1 faz durante a captura.

---

## 2. Arrangement × Session

Nas duas opções a fonte é a mesma: o transporte toca o Arrangement do `start_beat` ao
`end_beat`, e todas as faixas que seguem o Arrangement soam no Main. O que muda é
**onde** a faixa temporária grava.

| Aspecto | A. Gravar no Arrangement (#143) | B. Gravar num slot de Session da faixa temporária |
|---|---|---|
| Como dispara | `song.record_mode = True` + `start_playing()` | `track.clip_slots[0].fire(record_length=L, launch_quantized=False)` com o transporte parado |
| **Sobrescrever outras faixas** | **Alto.** Grava em toda faixa com `arm` **ou `implicit_arm`**. Se algo for armado durante a gravação (usuário, ou o auto-arm do Launchkey ao mudar a seleção), o Live faz punch-in **na hora** e substitui o trecho (D8). Exige desarmar tudo, zerar `implicit_arm` e vigiar a cada tick: ainda sobra uma janela de corrida. | **Nenhum por construção.** `record_mode` e `session_record` ficam desligados; só o slot disparado grava. Faixa armada ou auto-armada não grava nada. Resta o caso de o usuário apertar Record durante a captura: é detectado e aborta. |
| Automação | Com Automation Arm ligado, mexer num knob ou encoder durante a captura **escreve automação no Arrangement**. A LOM do #155 não mostra uma propriedade de Automation Arm do Arrangement (`session_automation_record` cobre só a Session?). | `session_automation_record` só afeta clips de Session tocando; o único é o nosso. Sem efeito no set. |
| Punch in/out | Precisa desligar e restaurar `punch_in`/`punch_out`. Senão, a gravação começa e termina na chave do loop. | Não se aplica (punch só vale para o Arrangement). |
| Loop | Desligar e restaurar: com loop ligado, a gravação vira *loop recording* com takes. | Desligar e restaurar também: o Arrangement daria a volta no `loop_end`. |
| Take lanes (Live 12) | Gravar no Arrangement pode criar take lanes. Irrelevante se só a faixa temporária estiver armada. | Não se aplica. |
| Back to Arrangement | Não acende sozinho. Mas faixas já "descoladas" (com clip de Session lançado antes) ficam mudas no Arrangement. O #143 aperta o botão sem perguntar, o que não tem desfazer. | **Acende**, porque a faixa temporária toca um clip de Session. Depois de apagar a faixa, conferir e apagar a luz (regra na seção 3.6). Pré-condição: começar com a luz apagada. |
| Count-in | Vale (início com transporte parado). `count_in_duration` é **só leitura** na LOM: não dá para desligar. Atrasa o início; tratado por `is_counting_in`. | Igual, se o lançamento do slot com o transporte parado fizer count-in (confirmar em E3). Mesmo tratamento. |
| Metrônomo | Desligar e restaurar. Com a SSL, o clique sai no Main e seria gravado. | Igual. |
| Record quantization | Só MIDI. Irrelevante se nenhuma faixa MIDI estiver armada, mas com auto-arm ela pode estar. | Irrelevante: só a faixa de áudio temporária grava. |
| Launch quantization | Não se aplica. | `launch_quantized=False` no `fire`. Com o transporte parado, o lançamento é imediato (confirmar em E2). |
| Exclusive Arm | Só leitura na LOM (`exclusive_arm`). Pela API, armar não desarma as outras. Restaurar vários `arm=True` funciona. | Igual. |
| Auto-arm (Launchkey) | **Perigoso**: `implicit_arm` grava. | Inofensivo: no máximo a seleção muda, e ela é restaurada. |
| Fim da gravação | Pelo tick: parar quando `current_song_time ≥ end`. Sai alguns ms a mais. Com punch-out daria para ser exato, à custa de mexer no loop. | **Exato em batidas**: `record_length` para a gravação sozinho, mesmo com automação de tempo. O clip passa a tocar em seguida, então o volume da faixa fica em −inf e o transporte para no tick seguinte. |
| Alinhamento | `clip.start_time` dá a posição exata no Arrangement. | A gravação começa junto com o transporte, em `start_time`. A posição real é confirmada pelo `current_song_time` no primeiro tick de gravação (confirmar em E2). |
| Desfazer | A gravação do Arrangement gera passo próprio, e mais passos se outras faixas gravarem por engano. | A gravação no slot gera um passo, só na faixa temporária. |

**Recomendação: B.** Ela elimina por construção o risco D8 e o da automação, que são os
únicos capazes de **estragar conteúdo** do Jerson. O resto (loop, metrônomo, luz do Back
to Arrangement, seleção) é estado de transporte ou de vista, que se restaura com
verificação.

**Plano B (se E2 falhar no 12.2.2):**
- se `fire()` não aceitar `record_length`, usar `fire()` sem argumentos e parar o
  transporte no tick em que `current_song_time ≥ end` (passa alguns ms; o
  `overshoot_s` vai no relatório);
- se disparar o slot com o transporte parado não iniciar a gravação, seguir para A, com
  todas as proteções da seção 6 (zerar `implicit_arm`, punch e loop desligados, abortar
  se algo for armado);
- a mudança para A pede nova aprovação do Jerson.

---

## 3. Sequência da captura (caminho B)

As APIs da LOM aparecem com o status: **(12.4)** = listada no mapa da LOM do PR #155,
gerado no 12.4. **(sonda)** = conferir no 12.2.2 pela sonda do item 0.4 antes de
escrever código.

### 3.1 Pré-condições (antes de qualquer escrita; recusa sem mexer em nada)
1. Nenhum job ativo, senão `capture_in_progress`.
2. `song.is_playing == False` (12.4). Não paramos a reprodução dele: `transport_running`.
3. `song.record_mode == False` e `song.session_record == False` (12.4).
   - Se `record_mode` já estiver ligado (Record apertado com o transporte parado),
     disparar o slot iniciaria o transporte **e** a gravação do Arrangement em todas as
     faixas armadas.
   - Resposta: `recording_armed`.
4. `song.is_counting_in == False` (12.4).
5. `song.back_to_arranger == False` (12.4).
   - Se estiver acesa, recusa com `arrangement_detached` e lista as faixas com
     `track.back_to_arranger == True` (12.4).
   - Com `return_to_arrangement=true`, a captura aperta o botão
     (`song.back_to_arranger = False`) e avisa que isso **não se desfaz**.
6. Intervalo:
   - `0 ≤ start_beat < end_beat`;
   - sem `end_beat`, usar o fim do último clip do Arrangement (ideia do #143,
     `_arrangement_end`) mais `tail_beats` (padrão 0; sugerir 1 compasso se houver
     reverb ou delay);
   - duração estimada `(end-start)·60/tempo` ≤ `max_seconds` (padrão 60, teto 600).
7. Sobra de captura anterior: nenhuma faixa com nome começando por `"MCP Resample"`.
   Senão, recusa com `leftover_capture_track` e índice/nome. Nunca apagar sozinho: pode
   ser dele.
8. Segurança: `read_only` falso e categorias `playback` e `structure` liberadas.

### 3.2 Retrato do estado (vira o plano de restauração)
Guardado no job e devolvido ao servidor, que grava em disco (seção 4.3):

| Campo | De onde | Restauração |
|---|---|---|
| `loop`, `metronome` | `song.loop`, `song.metronome` (12.4) | CAS (ver 3.6) |
| `start_time` | `song.start_time` (12.4) | CAS |
| `current_song_time` | `song.current_song_time` (12.4) | CAS, só com o transporte parado |
| `back_to_arranger` | `song.back_to_arranger` | regra própria (3.6) |
| armadas | para cada faixa com `can_be_armed`: identidade + `arm` | CAS: só rearma o que **nós** desarmamos e que continua desarmado |
| auto-armadas | `track.implicit_arm` (12.4) | **não mexemos**; só entra no relatório |
| monitoramento | `track.current_monitoring_state` + nome da entrada | não mexemos; gera aviso (3.5) |
| seleção | `song.view.selected_track`, `selected_scene`, `detail_clip` (12.4) | CAS, se o objeto ainda existir |
| metadados | `tempo`, compasso, `song.file_path`, `song.name`, volume do Master (dB por `str_for_value`), devices do Master (nome, classe, ligado), solo/mute das faixas, `count_in_duration` | só relatório |
| impressão digital do mixer | volume/mute/solo de todas as faixas e retornos, volume do Master | comparada no fim para o aviso `mixer_changed_during_capture` |

### 3.3 Preparação (escritas, cada grupo verificado no tick seguinte)
O comando `start_capture` devolve uma `DeferredOperation` exclusiva que executa estes
passos e termina quando a gravação começa (ou cai no rollback).

1. **Criar a faixa:** `song.create_audio_track(-1)` (12.4) via `_create_owned`. Sempre
   no fim, para não deslocar índices das faixas dele.
   - Nome: `"MCP Resample <job6>"` (prefixo fixo + 6 caracteres do job). O Live usa o
     nome da faixa no arquivo gravado (conferido: `Guitarra (Gojira) 0001 [2026-11-26
     215001].wav`), então o WAV também fica identificável.
   - Se a nova faixa cair dentro de um grupo (`is_grouped`), seguir e registrar.
2. **Entrada:** `track.input_routing_type = <Resampling>`, escolhido em
   `track.available_input_routing_types` (12.4) por `routing.category ==
   RoutingTypeCategory.rebounce` (sonda) ou, na falta disso, `display_name ==
   "Resampling"` (UI em inglês). Sem a opção: `resampling_unavailable` e rollback.
3. **Monitoramento Off:** `track.current_monitoring_state = 2`. O manual diz que o Live
   já silencia a faixa que reamostra, mas Off evita realimentação com a faixa armada.
4. **Volume −inf:** `track.mixer_device.volume.value = volume.min`. Com `record_length`,
   o clip **passa a tocar** quando a gravação termina e, sem isso, soaria no Main até o
   tick do stop. A gravação pega a entrada, antes do fader (confirmar em E4).
5. **Desarmar as outras:** para cada faixa armada, `track.arm = False`.
   - Na B, o motivo não é proteger o set. É **limpeza do som**: faixa de áudio armada
     com monitor Auto deixa a entrada da SSL (guitarra, ruído) chegar ao Main.
   - Desarmar primeiro e só então armar a temporária. Com Exclusive Arm a ordem é
     indiferente pela API, mas evita surpresa.
6. **Armar a temporária:** `track.arm = True`. No tick seguinte, conferir `track.arm` e
   `slot.will_record_on_start == True` (12.4), com `slot = track.clip_slots[0]` (o set
   sempre tem ao menos uma cena).
7. **Transporte:** `song.loop = False`, `song.metronome = False`.
8. **Posição:** `song.start_time = start_beat` e `song.current_song_time = start_beat`.
   No tick seguinte, conferir os dois.
   - Se `start_time` não aceitar escrita no 12.2.2, o plano B é disparar
     `continue_playing()` e o slot no **mesmo tick** e conferir a posição no primeiro
     tick de gravação.
   - Desvio > 0,05 batida: aborta com `start_position_mismatch`.
9. Fechar o passo de undo da preparação (fim da `DeferredOperation`).

Qualquer exceção ou divergência de leitura nos passos 1 a 8 dispara o **teardown**
(3.6), que apaga a faixa e restaura o que já foi mexido. O comando responde com
`rollback_complete`.

### 3.4 Gravação
1. **Disparar:** `slot.fire(record_length=L, launch_quantized=False)`, com
   `L = end_beat - start_beat` em batidas.
   - A assinatura com `record_length` e `launch_quantized` existe desde o Live 11
     (sonda).
   - Com o transporte parado, disparar um slot vazio de faixa armada inicia o
     transporte e a gravação (confirmar em E2).
2. **Acompanhar por polling no tick**, sem listeners (mais simples de testar, e nada de
   mudar estado dentro de callback). Cada tick lê `song.is_playing`,
   `song.current_song_time`, `song.is_counting_in`, `slot.has_clip`,
   `slot.clip.is_recording`, `song.record_mode`, `song.session_record`, `song.loop`,
   `song.metronome` e `song.tempo`.
3. **Estados:**
   - `counting_in` enquanto `is_counting_in`;
   - `recording` a partir do primeiro tick com `clip.is_recording`. Nesse tick, guardar
     `rec_start_song_time` e o relógio.
   - Progresso = `(current_song_time - start)/L`, limitado a 0..1.
4. **Fim normal:** `clip.is_recording` passa a `False` (o `record_length` foi atingido).
   No mesmo tick, `song.stop_playing()`. Estado `finishing` até `is_playing == False`.
5. **Fim pelo plano B** (sem `record_length`): quando `current_song_time ≥ end_beat`,
   `song.stop_playing()`. Parar o transporte encerra a gravação do slot.
6. **Ler o resultado** (com `is_playing == False` e `clip.is_recording == False`):
   - `clip.file_path` (12.4), `clip.sample_rate` (12.4), `clip.sample_length` (12.4,
     em amostras) e `clip.length` (batidas);
   - CPU: `application().average_process_usage`/`peak_process_usage` (12.4),
     amostrados durante a gravação. Pico > 0,95 gera o aviso `possible_dropouts`.

### 3.5 Avisos calculados (não bloqueiam; vão no relatório)
- `master_not_unity`: o fader do Master não está em 0 dB. O Resampling é pós-fader.
- `master_chain`: lista de devices ligados no Master (ex.: "Limiter (True Peak −1 dB)").
  Medir para mandar à master pede o Limiter desligado (`mix-e-master.md`).
- `live_input_monitored`: faixas com monitor **In** e entrada externa. O som ao vivo
  entra na captura. Não mudamos o monitoramento dele.
- `implicit_armed`: faixa MIDI auto-armada. Se ele tocar o teclado, entra na captura.
- `solo_active` / `muted_tracks`: a captura só tem o que está soando. É de propósito no
  1.4 (captura por faixa).
- `unsaved_set`: o arquivo vai para a pasta temporária (3.7).
- `cue_equals_main`: preview do browser durante a captura é gravado. É uma regra fixa
  de texto: a LOM não mostra o roteamento de Cue.
- `int_file_may_clip`: arquivo inteiro (`PCM_16`/`PCM_24`, lido pelo servidor com
  `soundfile.info().subtype`) e pico de amostra ≥ −0,01 dBFS. O Live mixa em ponto
  flutuante, mas grava 24 bits **cortando** acima de 0 dBFS, então o true peak real
  pode ser maior. Sugere Record Bit Depth = 32 (float).
- `tempo_changed`, `mixer_changed_during_capture`, `metronome_reenabled`,
  `loop_reenabled`: alguém mexeu durante a captura (seção 4.4).

### 3.6 Teardown (equivale ao `finally`; roda em **todo** caminho de saída)
Roda no Remote Script, **sem depender do servidor**: se o servidor cair, o Live se
restaura sozinho.

1. Se nós iniciamos o transporte e ele continua tocando: `song.stop_playing()`. Esperar
   `is_playing == False`, com limite de ticks.
2. `track.arm = False` na temporária.
3. Apagar a faixa temporária com `_owned_track_cleanup` (casamento por identidade, nunca
   por índice). Conferir no tick seguinte que sumiu.
4. **Restauração com comparação (CAS):** para cada campo do retrato, só escrevemos o
   valor original se o valor atual ainda for o que **nós** escrevemos.
   - Se ele mudou algo durante a captura (religou o metrônomo, armou outra faixa), a
     mudança dele vence.
   - O campo vai para `restore.skipped` com o motivo.
   - Ordem: armadas → `loop` → `metronome` → `start_time` → `current_song_time` →
     seleção.
5. **Back to Arrangement:**
   - estava apagada, está acesa agora e **nenhuma** faixa restante tem
     `back_to_arranger == True` → `song.back_to_arranger = False` (só a temporária, já
     apagada, estava descolada);
   - alguma faixa dele ficou descolada (ele lançou clip durante a captura) → não mexer e
     avisar;
   - se a luz se apaga sozinha ao apagar a faixa, conferir em E2.
6. Verificar tudo no tick seguinte. Falhas vão para `restore.failures` e
   `rollback_complete: false`, e o status manda conferir o set.
7. Passo de undo próprio em volta das escritas do teardown (begin/end no mesmo tick das
   escritas).

O arquivo gravado **não some** ao apagar a faixa: o histórico de undo ainda o referencia
(confirmar em E2). Por isso o teardown pode rodar logo após a gravação, sem esperar a
cópia. Isso reduz o tempo em que o set fica alterado.

### 3.7 Onde o Live grava e quando o WAV está pronto
- **Set salvo:** `<pasta do projeto>\Samples\Recorded\<nome da faixa> 0001
  [AAAA-MM-DD HHMMSS].wav`, mais um `.asd` (análise do Live). Conferido no Numb.
- **Set não salvo:** pasta definida em *Temporary Folder*. Nesta máquina é
  `Documents\Ableton\Live Recordings\<AAAA-MM-DD HHMMSS> Temp Project\Samples\Recorded\`.
  Conferido: há **132** "Temp Project" de 2024 a 2026, com **484 WAVs**. O Live **não
  limpa** essa pasta.
- Formato e bit depth vêm das Settings → Record, Warp & Launch (File Type WAV/AIFF, Bit
  Depth 16/24/32). A taxa é a do motor de áudio (48 kHz). O `ears` lê todos.
- **Caminho do arquivo:** `Clip.file_path` (12.4). O clip existe desde o início da
  gravação (`slot.has_clip` e `is_recording`), mas o Live só fecha o cabeçalho RIFF ao
  parar.
- **Critério de "pronto"**, conferido pelo servidor, que roda na mesma máquina:
  1. Remote Script em `done`, com `clip.is_recording == False` e o transporte parado;
  2. tamanho do arquivo estável em duas leituras com 250 ms de intervalo;
  3. `soundfile.info(path).frames == clip.sample_length` e `samplerate ==
     clip.sample_rate`;
  4. prazo de 10 s; depois disso, `file_not_finalized`.
- **Cópia:**
  - destino `%LOCALAPPDATA%\ableton-mcp-jj\capturas\<AAAAMMDD-HHMMSS>_<set>_b<start>-<end>.<ext>`;
  - `shutil.copy2` com até 10 novas tentativas de 200 ms em `PermissionError` (o Live
    pode manter o arquivo aberto);
  - conferir quadros e taxa da cópia;
  - ao lado, um `.json` com os metadados (seção 4.2);
  - **sem** destino livre vindo do modelo: o #143 aceita `destination_path` arbitrário e
    sobrescreve qualquer arquivo.
- **Original:** fica onde o Live gravou (padrão seguro, preserva o undo) e entra no
  manifesto `capturas\manifest.jsonl`. Opção futura: mandar para a Lixeira (decisão 9.3).

---

## 4. Modelo assíncrono

### 4.1 No Remote Script
- Classe `CaptureJob`: máquina de estados em Python puro, testável sem Live. Fica em
  `self._capture_job`, com um único job por vez.
- Estados: `preparing` → `armed` → `counting_in` → `recording` → `finishing` →
  `restoring` → `done` | `failed` | `cancelled` | `aborted`. Marcas: `partial`,
  `tainted`, `warnings[]`, `restore{restored, skipped, failures}`, `file{…}`.
- `update_display()` chama `self._advance_capture_job()` **antes** de
  `_drain_commands()`. Cada tick faz trabalho pequeno: lê ~10 propriedades. Os laços
  sobre todas as faixas ficam só na preparação e no teardown.
- Comandos novos:
  - `start_capture` (escrita): pré-condições + retrato + preparação numa
    `DeferredOperation` exclusiva (≤ 50 ticks, dentro dos 10 s). Termina com
    `{job_id, state: counting_in|recording, estimated_seconds, warnings, restore_plan}`.
    A partir daí o job anda sozinho.
  - `get_capture_status` (leitura): estado, progresso e, em `done`, `file{…}` e
    `restore{…}`. Liberado durante a captura.
  - `cancel_capture` (escrita, **liberado durante a captura**): marca o cancelamento.
    Devolve `DeferredOperation` que termina quando o teardown acaba. É idempotente: em
    job terminado, só confirma.
- **Trava de captura:** com job ativo, `_execute_command` recusa todo comando de escrita
  (exceto `cancel_capture`) com `capture_in_progress`. Comandos de leitura continuam
  liberados. Isso evita que o próprio modelo mexa no set no meio da captura. Não alcança
  o 1.8.1 na 9877 (ver 4.4).
- O job terminado fica guardado até o próximo `start_capture`, para o status continuar
  respondendo.
- `disconnect()` (Live fechando, Control Surface trocada, outro set abrindo): chama o
  teardown **síncrono e em melhor esforço** (stop, apagar faixa, restaurar), como o
  #143. Cada passo vai num `try`; os erros vão para o log.

### 4.2 No servidor MCP
Módulo `MCP_Server/capture.py`: registro de jobs, finalização, cópia e manifesto.
Ferramentas:

- `capture_audio(start_beat, end_beat=None, tail_beats=0, max_seconds=60,
  return_to_arrangement=False, wait=True)`:
  - `wait=True` (padrão, para o 1.2 encadear a análise):
    - envia `start_capture` e consulta `get_capture_status` a cada 0,5 s com
      `asyncio.to_thread`, mandando o progresso por `ctx.report_progress`;
    - no `done`, finaliza (3.7) e devolve o caminho da cópia + metadados.
    - Se a **chamada da ferramenta for cancelada** pelo cliente: blindar com
      `asyncio.shield`, mandar `cancel_capture(job_id)` e repassar o cancelamento.
      É o padrão que o `record_audio` atual já usa.
  - `wait=False`: devolve `job_id` na hora.
- `get_capture_status(job_id)`: espelha o Remote Script. Em `done`, faz a finalização
  (uma vez só) e devolve o caminho.
- `cancel_capture(job_id)`.
- Arquivo de job em `%LOCALAPPDATA%\ableton-mcp-jj\capturas\jobs\<job>.json`: guarda
  parâmetros, plano de restauração (por nome e índice das faixas, porque o `target_id`
  só vale enquanto o script estiver vivo) e o resultado.
  - Serve para diagnóstico depois de travamento: "a captura X não terminou; estado
    anterior era loop on, metrônomo on, faixas A e B armadas".
  - Não há restauração automática entre sessões do Live.
- Resultado para o 1.2:
  - `wav_path`, `sample_rate`, `channels`, `frames`, `duration_s`;
  - `start_beat`, `end_beat`, `tempo`, `signature` e
    `beat_offset_s = (ceil(start) - start)·60/tempo`;
  - `master{volume_db, devices[]}`, `warnings[]`, `partial`, `tainted`;
  - `restore{…}`, `original_path`, `undo_note`.
- Comandos novos em `is_modifying_command` (timeout de socket de 15 s, suficiente: a
  preparação leva poucos ticks).

### 4.3 Prazos e vigias
| Vigia | Onde | Limite | Ação |
|---|---|---|---|
| Preparação | `DeferredOperation` | 50 ticks / 10 s | rollback, `setup_timeout` |
| Gravação não começou | job | `count_in_s + 5 s` depois do `fire` (`count_in_s` sai de `count_in_duration` e do tempo) | abortar, `recording_not_started` (ex.: SSL desligada, ASIO parado) |
| Transporte parado no tempo | job | `current_song_time` sem avançar por 2 s com `is_playing` | abortar, `transport_stalled` |
| Estouro | job | `1,5 × estimado + 10 s` | abortar, `overrun` |
| Saltos do cursor | job | avanço entre ticks > avanço esperado + 1 batida, ou negativo | abortar, `playhead_moved` |
| Arquivo pronto | servidor | 10 s | `file_not_finalized` (o arquivo fica listado) |
| Remote Script mudo | servidor | 3 status seguidos com timeout | "diálogo modal aberto no Live?" (nota da skill). O job continua quando o Live voltar a chamar `update_display`. |

Um diálogo modal no Live para o `update_display`: o job congela junto e retoma depois.
Nesse caso, a gravação pode passar do fim (o `record_length` ainda corta no ponto
certo, mas o stop atrasa). Isso só vira aviso.

### 4.4 Se alguém mexer no Live durante a captura
| Evento | Detecção | Reação |
|---|---|---|
| Ele para o transporte | `is_playing` falso antes do fim | `stopped_early`: teardown e arquivo marcado `partial` (o 1.2 recusa parcial, salvo pedido explícito) |
| Aperta Arrangement Record ou Session Record | `record_mode` ou `session_record` verdadeiro | `aborted: user_started_recording`: stop + teardown. Ficar gravando por cima seria pior. |
| Arma outra faixa | `arm` mudou | Na B não grava nada. No teardown, a CAS deixa como ele pôs. Aviso. |
| Religa metrônomo ou loop | valor ≠ o nosso | `tainted` (clique pode estar no áudio, ou o Arrangement deu a volta) + `restore.skipped` |
| Muda tempo | `tempo` ≠ inicial | aviso `tempo_changed` (o `record_length` em batidas continua certo) |
| Clica no Arrangement e move o cursor | salto de `current_song_time` | abortar, `playhead_moved` |
| Apaga a faixa temporária | identidade sumiu | `aborted: capture_track_deleted` + restaura o resto |
| Lança clips de Session | `back_to_arranger` de faixas dele | aviso. Não mexer na luz no teardown. |
| Mexe em fader, mute ou solo | impressão digital do mixer diferente no fim | aviso `mixer_changed_during_capture` |
| O MCP 1.8.1 (9877) manda comandos | nada a bloquear (é outro Control Surface) | só a CAS e os avisos cobrem. A descrição da ferramenta pede para não usar os dois ao mesmo tempo. |
| Abre outro set ou fecha o Live | `disconnect()` | teardown em melhor esforço. Se ele **salvar** no diálogo antes de trocar, o set leva a faixa temporária e o estado da captura (seção 6). |

---

## 5. Testes

### 5.1 Com LOM falsa (padrão `tests/test_integrated_*.py` + `make_instance`)
LOM falsa, estendida a partir da do #143:
- objetos: `FakeSong`, `FakeTrack`, `FakeClipSlot`, `FakeClip`, `FakeRoutingType` (com
  `display_name` e `category`), `FakeView`;
- `ClipSlot.fire(record_length, launch_quantized)` inicia o transporte e a gravação;
- `advance(beats)` simula o tempo a cada `update_display()`;
- modo de escrita "assíncrona": o valor só aparece no próximo tick, para exercitar a
  verificação;
- falhas injetáveis por propriedade ou método;
- contadores de `begin/end_undo_step`.

Casos:
1. Caminho feliz (8 compassos):
   - estados na ordem e `file{path, sample_rate, sample_length}`;
   - **estado final da LOM falsa igual ao inicial**: faixas, armadas, loop, metrônomo,
     `start_time`, `current_song_time`, seleção, `back_to_arranger`;
   - undo balanceado.
2. Cada pré-condição recusa **sem nenhuma escrita**: tocando, `record_mode`,
   `session_record`, contagem, luz acesa, sobra "MCP Resample", intervalo inválido,
   longo demais, `read_only`, job ativo.
3. Falha em cada passo da preparação (sem Resampling, `arm` não pega, `start_time` com
   erro, `will_record_on_start` falso) → faixa apagada, estado restaurado,
   `rollback_complete: true`.
4. Count-in: `is_counting_in` por N ticks, depois `recording`.
5. Plano B: `fire()` sem `record_length` (TypeError) → stop pelo tick em `end`, com
   `overshoot_s`.
6. Interferências da tabela 4.4, uma por teste. Inclui a CAS: o metrônomo religado por
   ele fica ligado e aparece em `skipped`.
7. `cancel_capture` em cada estado; idempotente.
8. Trava: escrita recusada com `capture_in_progress`; leitura e `cancel_capture`
   liberadas.
9. Vigias: gravação não começa, tempo travado, estouro.
10. `disconnect()` no meio → teardown chamado.
11. Back to Arrangement: luz acesa só pela temporária → apagada no fim. Faixa dele
    descolada no meio → não mexe.
12. Servidor:
    - finalização com arquivo escrito aos poucos por uma thread (estabilidade);
    - `PermissionError` nas primeiras cópias;
    - `.json` de metadados;
    - cancelamento da ferramenta → `cancel_capture` enviado;
    - aviso `int_file_may_clip` com WAV de 24 bits saturado gerado no teste;
    - recusa de análise acima de 62,5 s a 48 kHz estéreo.
13. Cópia bundled idêntica (teste existente).

**O que a LOM falsa não prova** (fica para o Live real):
- se disparar o slot com o transporte parado inicia em `start_time`;
- o comportamento de `record_length` e do count-in;
- a luz do Back to Arrangement depois de apagar a faixa;
- quando o WAV é fechado e se ele continua no disco depois de apagar a faixa;
- o nome e a `category` do Resampling;
- se o volume −inf afeta a gravação;
- o agrupamento de undo;
- a interação com o auto-arm do Launchkey.

### 5.2 Itens para a sonda 0.4 (só leitura)
Acrescentar à tabela da seção 5 do `PLANO.md`:
- `ClipSlot.fire` (assinatura/`__doc__`), `ClipSlot.will_record_on_start`;
- `Song.start_time`, `is_counting_in`, `count_in_duration`, `back_to_arranger`,
  `session_automation_record`;
- `Track.implicit_arm`, `Track.back_to_arranger`;
- `RoutingType.category` (valores) e `display_name` do Resampling numa faixa de áudio;
- `Clip.file_path`, `sample_rate`, `sample_length`;
- `Application.average_process_usage`.

### 5.3 Roteiro no Live real
Pré-requisitos e preparação do set:
- fork instalado como `AbletonMCP_JJ` na 9878 (item 0.1), SSL ligada;
- **cópia** do `_teste-mcp.als`, nunca um set dele. Conteúdo:
  - 2 faixas MIDI com 8 compassos no Arrangement (bateria e baixo);
  - faixa "Calibração" com um WAV conhecido: seno de 1 kHz a −18 dBFS + ruído rosa,
    gerado com numpy e posto com `create_audio_clip`;
  - faixa de áudio "Guitar" (Ext. In 1, monitor Auto, **armada**);
  - uma faixa MIDI **selecionada** (auto-arm do Launchkey);
  - Limiter no Master;
  - loop ligado nos compassos 1–4, metrônomo ligado, count-in de 1 compasso;
  - marcador de início no compasso 3.

**Experimentos** (cada um isolado, com relato antes do próximo, regra 7 do plano):
- **E1** Criar a temporária + Resampling + monitor Off + arm.
  - Conferir `will_record_on_start`, o nome e a `category` do Resampling.
  - Apagar e olhar quantas entradas o Edit → Undo ganhou.
- **E2** `start_time=8`, `fire(record_length=16, launch_quantized=False)` com o
  transporte parado. Observar:
  - onde o transporte começa e quando `is_recording` liga;
  - o stop sozinho em 16 batidas e o clip tocando depois;
  - a luz do Back to Arrangement;
  - `file_path`, quadros = `sample_length`;
  - depois de apagar a faixa: o arquivo continua no disco? a luz apaga sozinha?
- **E3** O mesmo com count-in de 1 compasso: `is_counting_in` e ausência do clique no
  arquivo.
- **E4** Volume −inf na temporária: a gravação continua com sinal?
- **E5** Undo: passos separados (preparação/teardown) contra um grupo único. Ver o que o
  Edit → Undo mostra e o que um Ctrl+Z faz depois da captura.
- **E6 (D8)** Faixa MIDI selecionada e auto-armada + "Guitar" armada.
  - Capturar e comparar as notas da faixa MIDI antes e depois (`get_notes`).
  - Critério: **idênticas**, e "Guitar" armada de novo no fim.

**Resultado no Live real (30/11/2026, jj.6):** ver o diário do `PLANO.md`. Resumo das
premissas que caíram:
- `will_record_on_start` **não** serve de pré-condição: é False em slot parado mesmo com a
  faixa armada; só fica True depois do `fire`.
- O Session Record acende quando a gravação **começa** (depois do count-in), não no `fire`.
- `is_playing` vira False antes de o cursor parar: esperar o cursor assentar antes de
  restaurar `current_song_time`.

**Aceitação** (o "pronto quando" do 1.1):
- **A1** `capture_audio` em 8 compassos → WAV na pasta de capturas;
  `get_session_snapshot` + `get_transport` + armadas + seleção **iguais** antes e depois.
- **A2 Fidelidade**, com Master sem devices e fader em 0 dB:
  - `ears.analyze` da captura × do WAV de calibração → |ΔLUFS| ≤ 0,1 LU,
    |ΔTP| ≤ 0,2 dB;
  - deslocamento por correlação cruzada ≈ 0 amostras (prova o alinhamento do início).
- **A3** Com o Limiter ligado: true peak ≤ −1,0 dBTP e aviso `master_chain` presente.
- **A4** Interferências, uma por vez:
  - parar à mão;
  - religar o metrônomo;
  - apagar a temporária;
  - apertar Record;
  - `cancel_capture`;
  - matar o servidor MCP no meio: o Live se restaura sozinho.
- **A5** Set novo, sem salvar, a partir do template padrão (tem "Piano Cristalino"
  armada): arquivo em `Live Recordings\…Temp Project\Samples\Recorded` e `unsaved_set`
  no relatório.

---

## 6. Riscos e casos de borda

| # | Risco | Efeito | Mitigação |
|---|---|---|---|
| R1 | Semântica da LOM no 12.2.2 diferente do esperado (`fire(record_length)`, `start_time`, início do transporte pelo slot, count-in) | o desenho B não funciona como descrito | sonda 0.4 + E1–E3 **antes** de codificar; planos B definidos (seção 2); voltar para A só com aprovação |
| R2 | Live trava ou fecha no meio, ou ele salva o set no diálogo de troca de set | a faixa "MCP Resample …" fica no set; outras faixas desarmadas; loop e metrônomo desligados. A recuperação de travamento do Live restaura justamente esse estado. | teardown autônomo e no `disconnect()`; detecção de sobra pelo prefixo; plano de restauração salvo pelo servidor; mensagem com o que restaurar à mão |
| R3 | Interferência durante a captura: ele, o Launchkey ou o MCP 1.8.1 | captura não representa o set (`tainted`) ou restauração em conflito | trava no fork, CAS, impressão digital do mixer, aborto em Record e salto de cursor; a descrição da ferramenta pede para não mexer |
| R4 | Fidelidade da medida: pós-fader e pós-cadeia do Master (Limiter); 24 bits corta overs; som ao vivo monitorado, preview do browser ou metrônomo no Main; dropouts de CPU | LUFS/TP diferentes do esperado sem o usuário saber por quê | avisos da seção 3.5; recomendar Record Bit Depth 32 (float) para medir overs; calibração A2 |
| R5 | Limite do `ears` (~62,5 s a 48 kHz estéreo) | não mede a música inteira | `max_seconds=60` por padrão; decisão do 1.2 (9.2) |
| R6 | Histórico de undo poluído | Ctrl+Z depois da captura faz a faixa temporária reaparecer (com o clip) | passos curtos e nomeados; `undo_note` no relatório; E5 decide entre grupo único e passos separados |
| R7 | Arquivos sobrando | cada captura deixa ~17 MB/min (48 kHz, 24 bits, estéreo) em `Samples\Recorded` do projeto ou em `Live Recordings` (o Live nunca limpa: 484 WAVs lá hoje) | nome identificável ("MCP Resample …"); manifesto; Lixeira como opção (9.3) |
| R8 | Back to Arrangement aceso pela temporária e não apagado | as faixas dele parecem "descoladas" | regra 3.6 passo 5 + teste 11 + E2 |
| R9 | Set não salvo | WAV na pasta temporária; se ele salvar depois, o Live não leva o arquivo (não referenciado) | aviso `unsaved_set`; a cópia na pasta de capturas é a que vale |
| R10 | Taxa de amostragem | a análise depende da taxa do motor (48 kHz hoje; 44,1 kHz se cair no MME sem a SSL) | ler `clip.sample_rate` e do arquivo; o `ears` aceita 8–192 kHz; registrar no `.json` |
| R11 | Automação de tempo | a duração em segundos estimada sai errada | `record_length` em batidas está certo; o estimado só serve para vigia (folga de 1,5×) |
| R12 | Faixa temporária cai dentro de um grupo (última faixa agrupada) | só cosmético (o Resampling não depende disso) | registrar `is_grouped`; apagar igual |
| R13 | Diálogo modal (aviso de demo etc.) | o job congela; stop atrasado | o `record_length` corta certo; vigia no servidor avisa |
| R14 | Sem a SSL (ASIO falha), motor de áudio parado | transporte não anda | vigias `recording_not_started` / `transport_stalled` |

---

## 7. Reaproveitar o #143?

- **Licença:** o upstream `ahujasid/ableton-mcp` é MIT (o `LICENSE` do fork confere). O
  PR #143 é de Erik Jacobs (`thoraxe`), está aberto desde 13/10/2026, sem revisão nem comentários, e o próprio autor diz
  que não testou no Live. Pelo
  `inbound=outbound`, contribuição a projeto MIT segue a MIT.
- **Crédito**, pela regra 6 do plano: no commit,
  "Baseado em ideias e testes do PR ahujasid/ableton-mcp#143 (Erik Jacobs)". Sem @ na
  mensagem, para não notificar.
- **Aproveitar:**
  - a ideia e as mensagens das ferramentas (start/status/cancel);
  - `_arrangement_end` (padrão do `end_beat`);
  - a busca do Resampling (`available_input_routing_types` + `display_name`), com o
    plano B do Live 10 removido;
  - o monitor Off contra realimentação;
  - a lista do que desligar (loop, metrônomo);
  - o `disconnect()` chamando o teardown;
  - a LOM falsa e os 6 testes, como ponto de partida.
- **Precisa mudar** (o núcleo é reescrita):
  1. destino da gravação: Arrangement → slot de Session (seção 2);
  2. `implicit_arm` ignorado → irrelevante na B e reportado;
  3. `current_song_time` + `start_playing()` → `start_time` verificado (o #143 grava do
     lugar errado se o marcador de início estiver em outra posição);
  4. sem rollback: se o roteamento falhar, a faixa fica e as outras continuam
     desarmadas → preparação via `_create_owned` + teardown em todo caminho;
  5. restauração sem leitura de volta e sem CAS → verificada e por comparação;
  6. `back_to_arranger = False` incondicional → pré-condição + opção explícita;
  7. não confere `record_mode`, `session_record` nem `punch` → pré-condições;
  8. dispatch antigo (`schedule_message` + fila por comando) → job no `update_display`
     do fork, trava de escrita, `DeferredOperation` só na preparação e no cancelamento;
  9. a faixa não é apagada no fim (só no cancel) → teardown sempre apaga;
  10. `destination_path` livre, com sobrescrita → pasta fixa de capturas;
  11. espera o arquivo fechar → critério da seção 3.7;
  12. nome fixo "MCP Resample" → prefixo + id do job, e detecção de sobra.
- **Do #155**, que é a base da fase 2:
  - ler o estado de transporte (`record_mode`, `session_record`, `punch_*`,
    `count_in_duration`) e o `track.back_to_arranger`;
  - `get_set_info` (`is_saved` por `file_path`);
  - o mapa da LOM, usado aqui para marcar (12.4).
  - **Não copiar** o `get_track_meters`: ele faz `time.sleep` na thread principal do Live
    por até 10 s e congela a interface. O 1.5 do plano já prevê amostrar no servidor.

---

## 8. Esforço

| Parte | Tamanho |
|---|---|
| Sonda + experimentos E1–E6 (com ele e o Live aberto) | 1 sessão (pode mudar o desenho) |
| Remote Script: `CaptureJob`, 3 comandos, trava, `disconnect` (~400 linhas) | 1 sessão |
| Servidor: `capture.py`, 3 ferramentas, finalização e cópia (~250 linhas) | ½ sessão |
| Testes com LOM falsa (~25 casos, ~500 linhas) | 1 sessão |
| Roteiro de aceitação A1–A5 | ½ a 1 sessão |
| **Total** | **~4 sessões (G, como no plano)**; +½ se cair no plano B da seção 2 |

---

## 9. Decisões em aberto (do Jerson)

1. **Caminho B** (slot de Session tocando o Arrangement), com A só como plano B mediante
   nova aprovação. Recomendação: sim.
2. **Captura longa** (música inteira): a gravação aceita até 600 s, mas o `ears` mede até
   ~62 s a 48 kHz. Opções:
   - (a) medir só trechos de até 60 s;
   - (b) no 1.2, um caminho só de loudness por blocos que aceita arquivo longo.
   Recomendação: (a) agora, (b) quando ele pedir LUFS da faixa inteira.
3. **Arquivo original** em `Samples\Recorded` ou `Live Recordings`:
   - (a) deixar e listar no manifesto (padrão);
   - (b) mandar para a Lixeira depois de copiar e conferir. Se ele desfizer até a faixa
     temporária voltar, o clip fica offline, o que é inofensivo.
   Recomendação: (a) agora; (b) como opção `trash_original`.
4. **Faixas desarmadas na captura:** desarmar e restaurar (proposto) ou não tocar no
   `arm` e só avisar? Recomendação: desarmar. Faixa de guitarra armada com monitor Auto
   vaza ruído para o Main.
5. **Undo:** grupo único (um Ctrl+Z que não faz nada, mas pode engolir uma edição dele
   feita no meio) ou passos separados (Ctrl+Z traz a faixa temporária de volta).
   Decidir depois do E5. Recomendação inicial: passos separados.

## Apêndice: APIs da LOM usadas
- Song:
  - leitura e escrita: `is_playing`, `record_mode`, `session_record`, `loop`,
    `metronome`, `start_time`, `current_song_time`, `back_to_arranger`;
  - só leitura: `is_counting_in`, `count_in_duration`, `exclusive_arm`, `tempo`,
    `signature_*`, `file_path`, `name`;
  - métodos: `create_audio_track(-1)`, `delete_track(i)`, `stop_playing()`,
    `begin_undo_step()`/`end_undo_step()`;
  - vista: `view.selected_track`, `view.selected_scene`, `view.detail_clip`.
- Track: `arm`, `implicit_arm`, `can_be_armed`, `current_monitoring_state`,
  `input_routing_type`, `available_input_routing_types`, `mixer_device.volume`,
  `back_to_arranger`, `clip_slots`, `is_grouped`, `name`.
- ClipSlot: `fire(record_length, launch_quantized)`, `has_clip`, `clip`,
  `will_record_on_start`, `is_recording`.
- Clip: `is_recording`, `file_path`, `sample_rate`, `sample_length`, `length`.
- Application: `average_process_usage`, `peak_process_usage`.
- RoutingType: `display_name`, `category`.
