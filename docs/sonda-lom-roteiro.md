# Roteiro: sonda da LOM no Live real (item 0.4)

Objetivo: descobrir o que o Live **12.2.2** do Jerson expõe na Live Object Model,
antes de prometer qualquer ferramenta que dependa disso (regra 4 do `PLANO.md`).
O resultado preenche a seção 5 do plano.

## O que as duas ferramentas fazem (e o que nunca fazem)

| Ferramenta | Faz | Nunca faz |
|---|---|---|
| `lom_probe` | Resolve um caminho (`song`, `song.tracks[0].devices[1]`, `application.browser`…) e lista os nomes públicos de `dir()` em `callable`, `non_callable` e `nested_types`, com a classe/MRO do objeto e a versão do Live. Com `include_values: true`, lê só as propriedades não-callable (valores primitivos, tamanho de listas, nome da classe de objetos; um getter que falha vira entrada em `errors`) e traz em `docs` a docstring truncada de cada método. | Chamar método (nem no caminho, nem na listagem), escrever, abrir passo de undo, aceitar nome com `_` inicial, avaliar texto (não há `eval`). |
| `lom_check_apis` | Responde existe/não existe para a lista da seção 5, as APIs da captura (item 1.1) e extras, por busca estática do atributo no objeto certo do set e na classe `Live.<Módulo>.<Classe>`. Cada método/propriedade que existe vem com a docstring truncada (`doc`), que nas funções do Live traz a assinatura. Em `input_routing`, lista os nomes das rotas de entrada da primeira faixa de áudio e diz se alguma contém "Resampling". Acha plugin, rack, clip e slot com uma varredura limitada. | Chamar ou ler o atributo verificado; a busca olha só o dicionário da classe/instância. A única leitura deliberada é a lista de rotas de entrada (`available_input_routing_types` e `display_name` de cada rota). |

Só são feitas três chamadas de método: `application.get_major_version()`,
`get_minor_version()` e `get_bugfix_version()`, que só leem a versão.

Os dois comandos rodam na thread principal do Live, em segundo plano (cedem a vez
para comandos de escrita), e repartem o trabalho entre ticks: no máximo 64 leituras
ou 5 ms por tick.

## Pré-requisitos

1. Fork instalado **ao lado** do 1.8.1 (itens 0.1 e 0.3): Remote Script
   `AbletonMCP_JJ` na porta **9878** e MCP `AbletonMCP-dev` registrado no escopo
   do projeto. Não mexer no `AbletonMCP` (1.8.1, porta 9877).
2. Live 12.2.2 aberto no **set de teste** `Documents\Ableton\Projetos\_teste-mcp.als`,
   nunca num set dele. Transporte parado.
3. Para o `lom_check_apis` achar objetos de todos os tipos, o set de teste deve ter:
   - uma faixa MIDI com um clip MIDI no Session;
   - uma faixa de áudio com um clip de áudio;
   - um plugin VST3 numa faixa e, se possível, outro dentro de um Instrument Rack;
   - um Rack (Audio Effect Rack ou Drum Rack);
   - uma faixa de retorno.

As ferramentas recebem um objeto `params`. No Claude Code, com o MCP registrado
como `AbletonMCP-dev`, os nomes ficam `mcp__AbletonMCP-dev__lom_probe` e
`mcp__AbletonMCP-dev__lom_check_apis`.

## Passo a passo

1. **Conexão.** Rodar `get_session_info` pelo `AbletonMCP-dev`. Se `lom_probe` responder
   `missing capability 'lom_probe'`, o script instalado é antigo: reinstalar (item 0.3)
   e reiniciar o Live.
2. **Checagem geral.** Rodar `lom_check_apis` com `{"params": {}}`. Anotar:
   - `live_version.text` (esperado `12.2.2`) e `live_module` (esperado `true`);
   - `summary.exists`, `summary.missing` e `summary.unknown`;
   - em `objects`, o caminho de cada objeto usado (ex.: `objects.PluginDevice.path`).
   Se algo cair em `unknown` com `reason: "no_object"`, faltou aquele tipo de objeto
   no set: acrescentar ao set de teste e repetir. Se `live_module` for `true`, a
   coluna `on_class` já responde mesmo sem objeto.
3. **Captura (item 1.1).** Na mesma resposta:
   - `ClipSlot.fire` → ler o `doc`: a assinatura mostra se `fire` aceita duração de
     gravação (`record_length`) e lançamento quantizado. Se o `doc` vier cortado,
     repetir com `{"params": {"doc_chars": 1000}}`.
   - `Song.record_mode`, `Song.start_time`, `Song.back_to_arranger`,
     `Song.count_in_duration`, `Clip.file_path`, `Clip.sample_length`,
     `Clip.is_recording`, `ClipSlot.is_recording`: existe? propriedade? `doc`?
   - `input_routing`: faixa usada (`track_path`, primeira faixa de áudio que não é
     grupo), `names` e `has_resampling` (`true`/`false`; `null` se a lista veio
     incompleta ou não há faixa de áudio). Para conferir outra faixa, rodar
     `lom_probe` com `{"path": "song.tracks[N]", "include_values": true}` e ver
     `lengths.available_input_routing_types`.
4. **Sonda de objetos.** Rodar `lom_probe` em cada caminho abaixo e guardar as listas
   `callable` / `non_callable` (servem de referência para as fases seguintes). Com
   `"include_values": true`, guardar também `docs` (assinaturas dos métodos):
   - `song`, `song.view`, `song.master_track`, `song.return_tracks[0]`
   - `song.tracks[0]`, `song.tracks[0].view`, `song.tracks[0].clip_slots[0]`
   - o caminho do clip de `objects.Clip.path`
   - o caminho do plugin de `objects.PluginDevice.path` e o do rack de `objects.RackDevice.path`
   - `application`, `application.view`, `application.browser`
   Se `names_truncated` vier `true`, repetir com `"max_items": 2000`.
5. **Presets de plugin (D3, item 3.1).** Para cada plugin que importa (Kontakt,
   EZdrummer, AmpliTube, Arturia…), carregar no set de teste e rodar
   `{"params": {"path": "<caminho do plugin>", "include_values": true}}`.
   Anotar `lengths.presets` e `values.selected_preset_index`. Lista vazia ou erro
   em `errors` indica que aquele plugin não expõe presets pela API.
6. **Hipóteses novas (opcional).** `lom_check_apis` aceita
   `{"params": {"extra_checks": ["Track.View.device_insert_mode", "Song.foo"]}}`.
   Donos aceitos: `Application`, `Application.View`, `Browser`, `Song`, `Song.View`,
   `Track`, `Track.View`, `ClipSlot`, `Clip`, `PluginDevice`, `RackDevice`.
7. **Registrar.** Preencher a tabela abaixo, copiá-la para a seção 5 do `PLANO.md`
   e marcar o item 0.4. Anotar no "Diário" qualquer surpresa.

## Como ler a resposta de `lom_check_apis`

| Campo | Significado |
|---|---|
| `exists` | `true` = existe; `false` = não existe; `null` = sem objeto nem classe para checar |
| `kind` | `callable` (método), `property` (propriedade), `type` (classe aninhada) ou `value` |
| `on_instance` / `on_class` | resultado no objeto do set / na classe `Live.<Módulo>.<Classe>` (`null` = não checado) |
| `object_path` | caminho do objeto usado; dá para passar direto ao `lom_probe` |
| `doc` | docstring truncada do método/propriedade (assinatura no início, nas funções do Live); só aparece se existir |
| `input_routing` | `track_path`, `count`, `names` (até 64), `names_truncated`, `has_resampling` e, se for o caso, `reason`/`error`/`name_errors` |
| `scan` | nós visitados, se a varredura foi cortada (`node_limit`, `time_limit`, `tick_limit`) e erros do host |

## Limites e parâmetros

- `lom_probe`: `path` (padrão `song`; até 256 caracteres e 24 segmentos; índices ≥ 0),
  `include_values` (booleano JSON, padrão `false`), `max_items` (1..2000, padrão 1000;
  limita nomes listados e leituras), `max_ms` (10..5000, padrão 2000; tempo das leituras),
  `doc_chars` (0..1000, padrão 300; 0 desliga as docstrings). As docstrings somam no
  máximo 40 000 caracteres por resposta: métodos comuns primeiro, `add_/remove_*_listener`
  por último; o que passar disso conta em `docs_skipped`.
- `lom_check_apis`: `max_nodes` (1..8192, padrão 2048), `max_ms` (10..5000, padrão 2000),
  `extra_checks` (até 64), `doc_chars` (0..1000, padrão 300). A varredura olha até 128 faixas (mais retornos e master),
  64 devices por lista, 32 chains por rack, 4 níveis de rack, 256 slots por faixa e
  só o primeiro clip do Arrangement de cada faixa.
- Campo desconhecido, tipo errado ou valor fora da faixa: o comando recusa sem tocar
  no Live.
- Strings longas são cortadas em 256 caracteres (`truncated_strings`); `NaN`/`inf`
  viram `null` com a origem em `non_finite`.

## Se algo der errado

- **Timeout em tudo:** há um diálogo modal aberto no Live (ex.: aviso do trial).
  Pedir para ele apertar Enter no Live e repetir.
- **`safety_refused`:** o `safety.json` tem o comando em `deny_commands`. Ler não
  depende de mais nada da política.
- **Resultado parcial** (`values_complete: false` ou `scan.truncated: true`): repetir
  com `max_ms` maior ou com um caminho mais específico.

## Tabela para a seção 5 do `PLANO.md`

Preencher "Existe?" com sim/não, "Tipo" com método/propriedade e a origem
(instância, classe ou as duas).

| API | Existe? | Tipo | Observação |
|---|---|---|---|
| `Song.move_device` | ? | | |
| `Track.delete_device` | ? | | |
| `Track.create_midi_clip` (Arrangement) | ? | | |
| `Track.take_lanes` | ? | | |
| `PluginDevice.presets` | ? | | testar por plugin (3.1) |
| `PluginDevice.selected_preset_index` | ? | | testar por plugin (3.1) |
| `Browser.colors` | ? | | |
| `Browser.preview_item` | ? | | |
| `Clip.automation_envelope` | ? | | |
| `Song.capture_midi` | ? | | |
| `Song.tap_tempo` | ? | | |
| `Song.undo` / `Song.redo` | ? | | |
| `Track.insert_device` | ? | | PR #155 testou no 12.4 |
| `Song.is_modified` | ? | | |
| `ClipSlot.fire` | ? | | assinatura: aceita `record_length`? lançamento quantizado? (1.1) |
| `ClipSlot.is_recording` | ? | | captura (1.1) |
| `Clip.is_recording` | ? | | captura (1.1) |
| `Clip.sample_length` | ? | | captura (1.1) |
| `Song.start_time` | ? | | captura (1.1) |
| `Song.back_to_arranger` | ? | | captura (1.1) |
| `Song.record_mode` | ? | | captura (1.1) |
| `Song.count_in_duration` | ? | | captura (1.1) |
| `Track.available_input_routing_types` | ? | | nomes: … · tem "Resampling"? (1.1) |
| `Song.can_undo` / `Song.can_redo` | ? | | |
| `Song.re_enable_automation` | ? | | |
| `Song.create_return_track` / `delete_return_track` | ? | | |
| `Song.trigger_session_record` | ? | | |
| `Song.capture_and_insert_scene` | ? | | |
| `Song.set_or_delete_cue` | ? | | |
| `Song.View.select_device` | ? | | |
| `Track.create_audio_clip` | ? | | |
| `Track.duplicate_clip_to_arrangement` | ? | | |
| `Track.delete_clip` | ? | | |
| `Track.View.device_insert_mode` | ? | | posição do device ao carregar (D4, 3.3) |
| `ClipSlot.create_audio_clip` | ? | | o script já usa (12.0.5+) |
| `Clip.file_path` | ? | | captura (1.1) |
| `Clip.clear_envelope` | ? | | |
| `Clip.apply_note_modifications` | ? | | `modify_notes` depende disso |
| `RackDevice.insert_chain` | ? | | |
| `RackDevice.copy_pad` | ? | | |
| `RackDevice.store_variation` | ? | | |
| `Browser.stop_preview` | ? | | |
| `Browser.hotswap_target` | ? | | |
| `Application.open_dialog_count` | ? | | diálogo modal trava o script |
| `Application.press_current_dialog_button` | ? | | |
| `Application.View.show_view` | ? | | |
