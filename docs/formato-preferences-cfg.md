# Formato do `Preferences.cfg` do Live 12 (engenharia reversa, item 3B.4a)

Arquivo: `%APPDATA%\Ableton\Live <versão>\Preferences\Preferences.cfg` (Windows).
Leitor: `MCP_Server/live_prefs.py` (somente leitura). Ferramenta MCP: `get_live_preferences`.

## Resumo

- Analisadas **cópias** dos arquivos do Live 12.0.2, 12.0.5, 12.1.10 e 12.2.2 (59 KB a 212 KB).
  O original nunca foi aberto para escrita.
- A gramática abaixo explica **100% dos bytes** dos 4 arquivos: o parse termina exatamente no
  último byte, sem sobra e sem nenhum trecho `unknown`.
- Prova mais forte: um encoder (o de teste, em `tests/test_live_prefs.py`) regrava a árvore lida
  e gera um arquivo **idêntico byte a byte** ao original nos 4 casos.
- **Não há checksum**, campo de tamanho, offset nem padding (ver "Evidência sobre checksum").
- O que falta é **semântica**, não estrutura: o significado numérico de enums
  (`RecordBitDepth = 1` é 24 bits?), alguns campos internos e qual dispositivo de áudio está
  selecionado.

## Estrutura

Inteiros em little endian. `typeref` = byte `00` + 1 byte de tamanho + nome ASCII.

| Parte | Layout | Confiança |
|---|---|---|
| Cabeçalho | `ab 1e 56 78` (magic) · `u8` versão do formato (= 5) · `u32` revisão do esquema | alta para o layout; o significado da revisão é suposição |
| Tipo raiz | `typeref` (sempre `LivePreferences`) | alta |
| Esquema | `u32` nº de tipos, depois cada tipo: `typeref` · `i32` nº de campos (`-1` = contêiner) · campos | alta |
| Campo | `u32` nº de caracteres · nome UTF-16LE (sem terminador) · tipo: 1 byte de código primitivo (≠ 0) **ou** `typeref` de um tipo composto | alta |
| Valores | o objeto raiz, em profundidade, campos na ordem do esquema, sem separadores | alta |
| Composto | só os valores dos campos, em ordem | alta |
| Contêiner (`List<T>`, `Slot<T>`) | `u32 next_id` · itens · `00 00` (typeref vazio = fim) | alta |
| Item de contêiner | `typeref` do tipo **concreto** · `u32 id` · campos do tipo concreto | alta |

Revisão do esquema no cabeçalho: `0x2EFD` no 12.0.x e `0x2F57` no 12.1.10 e no 12.2.2.
Ela **não** muda entre 12.1.10 e 12.2.2, embora o esquema mude (ver "Diferenças entre
versões"). Por isso não serve, sozinha, como trava de versão.

### Tipos primitivos (código do campo)

| Código | Tipo | Bytes no valor | Exemplo de campo | Confiança |
|---|---|---|---|---|
| `0x10` | bool | 1 (`00`/`01`) | `ShowAllFiles`, `RemoteableBool.Value` | alta (nenhum valor ≠ 0/1 nos 4 arquivos) |
| `0x11` | int32 | 4 | `RemoteableInt.Value`, `RemoteableEnum.Value`, `ClockSourceIndex` | alta |
| `0x12` | float32 | 4 | `UserFloat.Value`, `AudioLatencyFloat.Value`, `SampleRate` | alta |
| `0x14` | string | `u32` nº de caracteres + UTF-16LE | `RemoteableString.Value`, `AsioDeviceName` | alta |
| `0x15` | ponto | 2 × int32 | `WindowPlacement.Position`/`Size` | alta |
| `0x16` | retângulo | 4 × int32 | `SongPrefData.VideoWindowRect` | alta (só 1 ocorrência) |
| `0x17` | float64 | 8 | `RemoteableDouble.Value` | alta |
| `0x18` | int64 | 8 | `FileRef.OriginalFileSize` | alta |
| `0x31` | blob | `u32` nº de bytes + bytes | só `MostlySecureCredentials.Data` | alta no tamanho; o conteúdo **nunca é decodificado** |
| `0x50` | lista de bytes | `u32` nº + bytes | `AudioChannelData.MonoArray`/`StereoArray` | alta no layout; semântica desconhecida |

Nenhum outro código aparece nos 4 arquivos. Código desconhecido = o leitor para e registra
`{"unknown": "<16 bytes em hex>", "offset": N, "reason": ...}` (não dá para saber o tamanho).

### Compostos, contêineres e polimorfismo

- Tipos "embrulho" de um campo só (`Value`): `RemoteableBool/Int/Enum/String/Float/Double`,
  `UserFloat`, `AudioLatencyFloat`, `FilterName`. No valor, ocupam só o primitivo.
- `PreferenceMembers` é um `List<Compound>`: cada item traz o nome do tipo concreto
  (`SongPrefData`, `ColorPrefData`, `RenderAudioPrefs`...). São 25 itens no 12.2.2.
- `List<AudioDevice>` mistura `AsioDevice`, `DeviceDirectSound` e `DeviceWaveOut`.
- `Slot<T>` usa o mesmo layout de lista, com 0 ou 1 item (`Slot<Credentials>`, `Slot<FileRef>`...).
- `id` e `next_id`: identidades de objeto dentro do contêiner. `next_id` é sempre maior que
  todos os `id`. Ex.: `RecentDocs` tem `next_id` 167 e ids decrescentes 166, 165, 158...
  O significado exato (contador de criação?) é suposição. Um escritor deve preservá-los.
- O esquema só declara os tipos concretos que aparecem nos dados. Ex.:
  `HardwareControllerPreferences` não existe no 12.2.2 porque a lista está vazia. Dois
  arquivos da mesma versão podem ter esquemas diferentes.
- Nomes de campo podem ter colchetes: `MidiPreferences.ScriptPrefs[0]` a `ScriptPrefs[6]`
  (os 7 slots de Control Surface) são 7 campos distintos.

### Números (12.2.2)

| Medida | Valor |
|---|---|
| Tipos | 91 (68 compostos, 23 contêineres) |
| Declarações de campo | 383 (332 nomes distintos) |
| Folhas na árvore compacta | 9.746 |
| Maior bloco | ~8 mil folhas em `SongAgent.AudioInOut` (100 dispositivos MME/DirectSound) |
| Tempo de parse | ~0,06 s |

## Evidência sobre checksum

1. O parse consome o arquivo inteiro; os últimos bytes (`00 00 00 00 01 01`) são
   `TakeOverModeEnum = 0`, `IsPanamaToggleVisible = true` e
   `IsPanamaStartStopSyncEnabled = true`. Não é rodapé.
2. Os únicos bytes fora da árvore de valores são o magic, a versão (5) e a revisão. A revisão
   é igual em 12.1.10 e 12.2.2 com conteúdos diferentes, então não é hash do conteúdo.
3. Re-serializar a árvore reproduz os 4 arquivos byte a byte, sem calcular nada.

Conclusão: **não há checksum no arquivo** (confiança alta). Ainda **não** foi testado se o Live
valida algo por fora, como faixas de enum ou outro arquivo. Isso é o experimento 3B.4b.

## Diferenças entre versões (esquema)

| De → para | Mudanças |
|---|---|
| 12.0.2 → 12.0.5 | + `ProjectCollectAndSaveOptions`; `AxPrefData` +3 campos; `SongPrefData`: − `ClipBreakoutViewHeight`, − `ScrollBarsAlwaysVisible`, + `ScrollBarVisibility` |
| 12.0.5 → 12.1.10 | − `TreeableIdentifier`; `AxPrefData` (− `SpeakInfoText`), `BrowserPrefData`, `FilterViewState`, `ContentBrowser*`, `TreeViewState`, `Routable`, `SongPrefData` (+ `BrowserIsFullHeight`, + `DeviceBreakoutViewHeight`, − `DockViewGuestHeight`), `LivePreferences` (+ histórico de undo) |
| 12.1.10 → 12.2.2 | `LivePreferences` + `EnableGpuRendererEnum`; `RenderAudioPrefs` + `RenderCuePoints`/`IsRenderCuePointsAvailable` |

Como o formato é autodescritivo, o leitor lê qualquer uma das versões sem tabela fixa.

## Hash do esquema (trava para escrita futura)

- `type_hashes(schema)`: hash de 12 hex por tipo (nome + campos + tipos + ordem).
- `schema_hash(schema)`: hash de 16 hex de tudo, independente da ordem de declaração. Varia
  com os tipos concretos presentes, então é só para diagnóstico.
- `schema_compatibility(schema, types=None)`: compara com `KNOWN_TYPE_HASHES["12.2.2"]` (20 tipos
  centrais: `LivePreferences`, `SongPrefData`, `ThemeSettings`, `MidiPreferences`, portas MIDI,
  `AudioInOut`, embrulhos `Remoteable*`...).
  - Devolve `known_as = "12.2.2"` só se todos baterem e a versão do formato for 5.
  - Com `types=[...]` compara só os tipos no caminho de um campo; tipo fora da tabela vem em
    `unverified_types` e reprova.
  - Hoje: 12.2.2 é reconhecido. O 12.1.10 não, porque difere em `LivePreferences`. O
    `SongPrefData` dele é igual ao do 12.2.2.

## Privacidade

Tudo o que é mascarado sai como `"***"`. A regra está em `is_sensitive_name`.

1. **Tudo dentro de `Slot<Credentials>`** é mascarado, qualquer que seja o nome do campo ou do
   tipo concreto. O mesmo vale para tipos cujo nome é sensível pela regra 2, como
   `MostlySecureCredentials`.
2. **Fora disso**, o nome do campo é dividido em tokens CamelCase. Exemplos:
   - `SessionAutomationRecordingInArmedTracksOnly` vira session, automation, recording...;
   - `APIKey` vira api, key;
   - `Md5OfSecret` vira md, 5, of, secret.

   O campo é mascarado se algum token (sem diferenciar maiúsculas e aceitando plural em "s")
   for:
   - Credential, Token, Password, Secret, Email, Account, Serial, Unlock, Auth,
     Authorization, Authentication ou Cookie;
   - "Key" logo depois de Api, License, Private, Access, Secret ou Auth (`ApiKey`,
     `LicenseKey`, `PrivateKeys`);
   - "Session" logo antes de Id, Token ou Cookie (`SessionId`, `SessionToken`).
3. **"Key" e "Session" sozinhos não mascaram.** Continuam visíveis, por exemplo:
   - `ComputerKeyboardIsEnabled`, `KeyTreeViewState`, `AreAutoKeywordsEnabled`,
     `HorizKeywordsSizeManager` e `WrapKeyboardNavigation`;
   - `SessionAutomationRecordingInArmedTracksOnly`, `MixerInSession` e os toggles `Session*`
     do mixer.
4. A regra vale também para as chaves de `PreferenceMembers`: `AuthorizationsAndTrialPrefsModel`
   sai inteiro como `"***"`. Nas cópias do 12.0.5, 12.1.10 e 12.2.2 é o único caminho mascarado.

Outras proteções:
- Trecho desconhecido dentro de contexto sensível sai com `unknown: "***"`.
- Blobs nunca são decodificados; aparecem só como `{"blob_bytes": n}`.
- Busca por valor (`=texto`) ignora valores mascarados.

Conferido nas cópias reais com a regra atual: as 5 strings/blobs de credencial presentes em
12.0.5 e 12.1.10 não aparecem em nenhuma saída. Foram testados `parse` e os filtros vazio,
Auth, Email, Credential, `=@`, Data, Secret, Session, Key e Id.

## O que ficou desconhecido (semântica)

| Item | Situação |
|---|---|
| Valores de enum (`RemoteableEnum`) | Lidos como inteiros crus. Hipóteses **não verificadas**: `CountInInBars` 1 = 1 compasso; `RecordBitDepth` 1 = 24 bits; `RecordFileType` 0 = WAV; `DefaultWarpMode` 0 = Beats. Conferir na tela antes de usar. |
| Dispositivo de áudio selecionado | Não é explícito. Hipótese: maior `HistoryOpenCount` dentro da arquitetura ativa (o SSL tem 91, o maior entre os ASIO). |
| `MonoArray`/`StereoArray` | Layout claro; parece máscara de canais ativos (`[1,0]` com 4 canais), sem confirmação. |
| `id`/`next_id` | Identidade de objeto; papel exato desconhecido (preservar). |
| Revisão do cabeçalho (`u32`) | Muda entre 12.0.x e 12.1.x; não muda 12.1→12.2. |
| `WindowPlacement.Type`, `ChooserValue`, `SyncMode`, `SmptFormat`, `TakeOverModeEnum` | Inteiros crus. |
| Conteúdo de `MostlySecureCredentials.Data` | Propositalmente não analisado. |

## Campos úteis (12.2.2, valores de exemplo não sensíveis)

Caminhos como a ferramenta mostra (embrulhos `Value` colapsados). `PM.` = `PreferenceMembers.`

### MIDI

| Caminho | Tipo | Exemplo |
|---|---|---|
| `SongAgent.MidiIO.Preferences.InDevicePrefs[i].Name` | string | `SSL 2+ MIDI` (22 entradas) |
| `...InDevicePrefs[i].TrackOnOff` / `SyncOnOff` / `RemoteOnOff` | bool | `true` / `true` / `true` |
| `...InDevicePrefs[i].MpeModeOn` | bool | `true` |
| `...InDevicePrefs[i].UserPortName`, `SyncLatency`, `SyncMode`, `SmptFormat`, `SmptOffset` | string/float/enum/enum/double | `""`, `0.0`, `2`, `4`, `0.0` |
| `SongAgent.MidiIO.Preferences.OutDevicePrefs[i].Name` / `TrackOnOff` / `SyncOnOff` / `RemoteOnOff` | string/bool | `Launchkey MK4 61 MIDI` / `true` / ... |
| `...OutDevicePrefs[i].MidiClockMode`, `ResyncStyle` | enum | inteiros |
| `SongAgent.MidiIO.Preferences.ScriptPrefs[0..6].SelectedRemotePackageName` | string | `Launchkey_MK4`, `AbletonMCP`, `None` |
| `...ScriptPrefs[n].SelectedInDeviceName` / `SelectedOutDeviceName` | string | `Launchkey MK4 61 MIDI (Port 2)` |
| `SongAgent.MidiIO.Preferences.TakeOverModeEnum` | enum | `0` |
| `SongAgent.MidiIO.Preferences.IsPanamaStartStopSyncEnabled` | bool | `true` |

### Áudio

| Caminho | Tipo | Exemplo |
|---|---|---|
| `SongAgent.AudioInOut.ArchitectureClassName` | string | `AsioArchitecture` |
| `SongAgent.AudioInOut.LastUsedArchitectureName` | string | `ASIO` |
| `SongAgent.AudioInOut.AudioInOutData.SampleRate` | float32 | `48000.0` |
| `SongAgent.AudioInOut.PrefDeviceList[k].ArchitectureClassName` | string | `WinMmeArchitecture` / `AsioArchitecture` |
| `...PrefDeviceList[k].CompensateLatencyInMs` | float32 | `0.0` |
| `...PrefDeviceList[k].DeviceList[n].@type` | tipo | `AsioDevice` |
| `...DeviceList[n].AsioDeviceName` | string | `Solid State Logic ASIO Driver` |
| `...DeviceList[n].BufferSize` | float32 | `512.0` |
| `...DeviceList[n].InChannelData.NumPhysicalChannels` | int32 | `4` |
| `...DeviceList[n].HistoryOpenCount` | int32 | `91` |
| `PM.TempoFollowerPrefData.AudioInputRoutable.Target` | string | `AudioIn/External/S0` |

### Gravação, warp e transporte (`PM.SongPrefData.*` salvo indicação)

| Campo | Tipo | Exemplo |
|---|---|---|
| `ExclusiveArm` / `ExclusiveSolo` | bool | `true` / `true` |
| `CountInInBars` | enum | `1` |
| `MetronomePreset` | string | `Classic.adg` |
| `MetronomeEnableOnlyWhileRecording` | bool | `false` |
| `RecordBitDepth` / `RecordFileType` | enum | `1` / `0` |
| `StartTransportWithRecord` / `StartTransportWithTapTempo` | bool | `true` / `true` |
| `RecordOnSceneLaunch`, `AutomationArm` | bool | `false`, `false` |
| `DefaultWarpMode`, `LongClipAutoAutoWarp` | enum/bool | `0`, `false` |
| `ClipDefaultQuantisation`, `ClipDefaultLaunchMode`, `SelectOnLaunch` | enum/enum/bool | `0`, `0`, `true` |
| `CreateAnalysisFile`, `ClipDefaultHiQ`, `ChaseNotes` | bool | `true`, `true`, `true` |
| `PM.RecordManagerPrefs.RestartOnDropouts` / `SilenceWaitTime` | bool/int | `false` / `10` |
| `PM.RenderAudioPrefs.BitDepth` / `FileType` / `SampleRate` / `DitherType` / `Normalize` / `EncodeMp3` | enum/bool | `0` / `0` / `3` / `2` / `false` / `true` |

### Interface

| Caminho | Tipo | Exemplo |
|---|---|---|
| `ThemeSettings.ThemeFileName` | string | `Default Dark Neutral Medium` |
| `ThemeSettings.UseDefault` / `FollowSystemMode` | bool | `true` / `true` |
| `ThemeSettings.Mode` / `Tone` / `Contrast` | enum | `1` / `1` / `0` |
| `GuiScalingFactor` | float32 (%) | `100.0` |
| `AreGuiScalingFactorsLinked` | bool | `true` |
| `EnableGpuRendererEnum` | enum | `0` |
| `PM.ColorPrefData.AdjustableBrightness` / `AdjustableGridOpacity` | float32 | `100.0` / `100.0` |
| `PM.SongPrefData.ShowWaveformZoomUnitsAsDb` | bool | `false` |
| `PM.SongPrefData.HighlightScale` / `ScrollBarVisibility` | bool/enum | `true` / `0` |
| `PM.PluginManager.MultipleWindows` / `AutoHidePluginWindow` / `AutoOpenCustomEditor` | bool | `true` / `true` / `true` |
| `PM.Vst2Preferences.IsCustomPathEnabled`, `PM.Vst3Preferences.AreSystemPathsEnabled` | bool | `true`, `true` |
| `PM.ImproveProductExperienceData.SendUsageStatistics` | bool | `false` |

## API e ferramenta

- `find_preferences_file(version=None)`: maior `Live 12.*` que tenha `Preferences.cfg`.
  Aceita prefixo (`"12.1"` = maior 12.1.x). Só dígitos e pontos, e só Live 12.
- `read_preferences_bytes(path)`: leitura binária (`rb`), recusa arquivo acima de 32 MB.
- `parse(data)` devolve `format`, `schema` (hash/compatibilidade), `complete`, `problems` e
  `values` (árvore compacta e mascarada).
  - `parse_raw(data)` guarda ids e `next_id`, e é a base para um escritor.
- `search(tree, pattern)`: substring ou glob sem diferenciar maiúsculas; `|` separa
  alternativas, `=` no início busca em valores de texto.
- `get_live_preferences(filter="", max_items=200, version="")`: offline, roda em thread.
  - Devolve `items` (caminho → valor), `total_matches`, `truncated`, `complete`, `schema_hash`
    e `schema_known_as`.
  - Com filtro vazio, também `sections` (contagem de folhas por seção).

## Viabilidade da escrita (3B.4b)

**O que já está provado (em memória, sem tocar arquivo real):**

| Teste | Resultado |
|---|---|
| Regravar a árvore lida | Idêntico byte a byte nos 4 arquivos |
| Trocar `ShowWaveformZoomUnitsAsDb` de `false` para `true` | Muda **1 byte**; mesmo tamanho; ao reler, só essa folha mudou |
| Trocar `MetronomePreset` por uma string 15 caracteres maior | Arquivo +30 bytes; reparse completo; só essa folha mudou |

**Bool no lugar:** basta trocar 1 byte (`00` ↔ `01`).
- O offset muda de arquivo para arquivo, porque depende do tamanho das strings anteriores.
  Por isso ele tem de vir do parse, nunca ser fixo.
- Nada mais guarda tamanho ou offset, então nada mais precisa mudar.

**String de tamanho diferente:**
- Trocar o `u32` de contagem e o UTF-16; o resto do arquivo só desloca.
- Não há ponteiros, tamanhos de bloco nem checksum para recalcular.
- O caminho seguro é re-serializar o arquivo inteiro a partir de `parse_raw` (como o encoder
  de teste), em vez de remendar bytes.

**O que falta para o 3B.4b/c:**
1. Mover o encoder dos testes para um módulo de escrita.
2. Exigir antes de gravar:
   - Live fechado (processo ausente);
   - `format.version == 5`;
   - `schema_compatibility(schema, types=<tipos no caminho do campo>)` com
     `known_as == "12.2.2"`;
   - parse `complete` sem `problems`.
3. Gravar com segurança:
   - backup com data e SHA-256;
   - escrita atômica (arquivo temporário + `os.replace`);
   - releitura conferindo que **só** as folhas pedidas mudaram;
   - ids, `next_id` e o slot de credenciais intocados (re-emitidos como lidos).
4. Experimento real com o Live (a parte que este item não cobre):
   - mudar 1 bool, abrir o Live, conferir na tela, fechar e reler;
   - depois, uma string de tamanho diferente.

**Avaliação de risco:**
- Risco **estrutural baixo**: gramática completa, round-trip exato e nenhum checksum.
- Risco **semântico médio**: valores de enum ainda sem mapa e possíveis validações do Live ao
  abrir (pode descartar ou zerar as preferências).
- Por isso: backup obrigatório, escrita só com o Live fechado e lista permitida pequena,
  começando por bools.
