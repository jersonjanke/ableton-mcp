"""Status-bar messages: Live shows, in pt-BR, what each write command is doing.

Only writes are announced (reads would flicker), plus the progress of a
resample capture. Showing a message must never change a command's outcome.
"""

import types

import pytest

from tests.test_remote_script_bridge import _load_script_module, make_instance


class Param(object):
    def __init__(self, name):
        self.name = name


class Device(object):
    def __init__(self, name, params=(), chains=()):
        self.name = name
        self.parameters = [Param(p) for p in params]
        self.chains = list(chains)


@pytest.fixture
def rs():
    return _load_script_module()


@pytest.fixture
def live(rs):
    inst = make_instance(rs)
    shown = []
    inst.show_message = shown.append
    delay = Device("Simple Delay", ["Device On", "Feedback"])
    rack = Device("Audio Effect Rack", chains=[types.SimpleNamespace(devices=[Device("Saturator", ["Drive"])])])
    piano = types.SimpleNamespace(name="Piano Cristalino", devices=[Device("Piano V3")])
    guitar = types.SimpleNamespace(name="Guitarra Clean", devices=[Device("Tuner"), delay, rack])
    reverb = types.SimpleNamespace(name="A Reverb", devices=[])
    main = types.SimpleNamespace(name="Main", devices=[Device("Limiter", ["Gain"])])
    inst._song = types.SimpleNamespace(tracks=[piano, guitar], return_tracks=[reverb], master_track=main,
                                       stop_all_clips=lambda *a, **k: None)
    return inst, shown


def text(inst, command_type, **params):
    return inst._status_for(command_type, {"type": command_type, "params": params})


# ------------------------------------------------------------------ pure text

def test_status_line_prefixes_flattens_and_caps(rs):
    assert rs.status_line(None) is None
    assert rs.status_line("dando play") == "◆ Claude: dando play"
    assert rs.status_line("renomeando\n a faixa") == "◆ Claude: renomeando a faixa"
    long_line = rs.status_line("x" * 500)
    assert len(long_line) == rs.STATUS_MAX_CHARS and long_line.endswith("...")


@pytest.mark.parametrize("uri, name", [
    ("query:Plugins#VST3:Arturia:Piano%20V3", "Piano V3"),
    ("query:AudioFx#Simple%20Delay:Dotted%20Eighth%20Note.adv", "Dotted Eighth Note"),
    ("query:UserLibrary#Piano%20Cristalino.vstpreset", "Piano Cristalino"),
    ("query:AudioFx#Tuner", "Tuner"),
    ("", None), (None, None), (42, None),
])
def test_browser_names_are_readable(rs, uri, name):
    assert rs.status_browser_name(uri) == name


def test_texts_build_without_live(rs):
    """No label callbacks: numbers stand in for names, nothing raises."""
    assert rs.status_message("add_notes_to_clip", {"track_index": 1, "clip_index": 0, "notes": [{}] * 3}) == \
        "escrevendo 3 notas na faixa 2 (slot 1)"
    assert rs.status_message("set_track_mixer", {"track_type": "master", "volume_db": -6}) == \
        "mixer da faixa Main: volume -6.0 dB"
    assert rs.status_message("get_session_info", {}) is None
    assert rs.status_message(None, {}) is None
    assert rs.status_message("set_tempo", "not a dict") == "mudando o tempo"


def test_hostile_params_never_raise(rs):
    weird = {"track_index": True, "clip_index": -3, "notes": "abc", "volume_db": "loud", "tempo": float("nan"),
             "device_path": "x", "position": None, "cue_index": 1.5, "commands": [None, 3, {"type": 9}]}
    for command in list(rs.INTEGRATION_COMMANDS) + rs.SCRIPT_CAPABILITIES:
        rs.status_message(command, weird)


# ------------------------------------------------------------------ labels from the set

def test_reads_are_not_announced(live):
    inst, _ = live
    for command in ("get_session_info", "get_session_snapshot", "get_device_chain", "search_browser",
                    "get_capture_status", "cancel_capture", "inspect_rack", "lom_probe"):
        assert text(inst, command) is None, command


def test_every_write_has_a_text(live, rs):
    inst, _ = live
    writes = [c for c in rs.SCRIPT_CAPABILITIES if inst._is_mutating_command(c)]
    assert "batch_commands" in writes and "start_capture" in writes
    for command in writes:
        line = text(inst, command)
        assert line and line != command.replace("_", " "), command


def test_track_and_device_names_come_from_the_set(live):
    inst, _ = live
    assert text(inst, "load_instrument_or_effect", track_index=0, uri="query:Plugins#VST3:Arturia:Piano%20V3") == \
        "carregando Piano V3 na faixa Piano Cristalino"
    assert text(inst, "set_device_parameter_value", track_index=1, device_index=1, parameter_index=1, value=.5) == \
        "ajustando Feedback em Simple Delay na faixa Guitarra Clean"
    assert text(inst, "set_device_parameter_value", track_index=1, device_path=[2, 0, 0], parameter_index=0) == \
        "ajustando Drive em Saturator na faixa Guitarra Clean"
    assert text(inst, "move_device", track_index=1, device_index=0, position=0) == \
        "movendo Tuner para a posição 1 na faixa Guitarra Clean"
    assert text(inst, "delete_device", track_type="master", device_index=0) == "removendo Limiter da faixa Main"
    assert text(inst, "set_track_mixer", track_type="return", track_index=0, panning=0.2, mute=False) == \
        "mixer da faixa A Reverb: pan, mute off"


def test_missing_targets_fall_back_to_numbers(live):
    inst, _ = live
    assert text(inst, "fire_clip", track_index=9, clip_index=2) == "tocando o clip na faixa 10 (slot 3)"
    assert text(inst, "delete_device", track_index=0, device_index=7) == "removendo device 8 da faixa Piano Cristalino"


def test_batch_summary_names_the_kinds_of_work(live):
    inst, _ = live
    commands = [{"type": "create_midi_track", "params": {}}, {"type": "load_instrument_or_effect", "params": {}},
                {"type": "add_notes_to_clip", "params": {}}, {"type": "add_notes_to_clip", "params": {}},
                {"type": "set_track_mixer", "params": {}}, {"type": "set_track_name", "params": {}}]
    assert text(inst, "batch_commands", commands=commands) == \
        "aplicando um lote de 6 ações (faixas, devices, notas, +2)"


# ------------------------------------------------------------------ through the dispatcher

def test_write_is_announced_before_it_runs_and_reads_stay_quiet(live):
    inst, shown = live
    inst._execute_command({"type": "get_session_info", "params": {}})
    assert shown == []
    response = inst._execute_command({"type": "stop_all_clips", "params": {}})
    assert shown == ["◆ Claude: parando todos os clips"]
    assert response["status"] == "success"


def test_failed_write_says_so(live):
    inst, shown = live
    response = inst._execute_command({"type": "set_track_name", "params": {"track_index": 99, "name": "X"}})
    assert response["status"] == "error"
    assert shown == ["◆ Claude: renomeando a faixa 100 para X", "◆ Claude: falhou: renomeando a faixa 100 para X"]


def test_safety_refusal_is_shown(live, rs, monkeypatch):
    inst, shown = live
    monkeypatch.setattr(rs, "load_safety_config", lambda: rs.validate_safety_config({"read_only": True}))
    response = inst._execute_command({"type": "stop_all_clips", "params": {}})
    assert response["status"] == "error"
    assert shown == ["◆ Claude: recusado pela política de segurança: parando todos os clips"]


def test_broken_status_bar_never_changes_the_outcome(live):
    inst, _ = live
    logged = []
    inst.log_message = logged.append

    def boom(message):
        raise RuntimeError("no status bar")
    inst.show_message = boom
    response = inst._execute_command({"type": "set_track_name", "params": {"track_index": 0, "name": "Novo"}})
    assert response["status"] == "success"
    assert inst._song.tracks[0].name == "Novo"
    assert any("Status message failed" in line for line in logged)


def test_deferred_failure_is_announced(live, rs):
    inst, shown = live

    def step():
        raise rs.CommandFailure("completion_timeout", "never appeared")
    operation = rs.DeferredOperation(step)
    operation.status_text = "carregando Piano V3 na faixa Piano Cristalino"
    request = rs._CommandRequest({"type": "load_instrument_or_effect", "params": {}}, rs._command_clock() + 5)
    assert request.begin()
    assert inst._advance_operation(request, operation) is True
    assert shown == ["◆ Claude: falhou: carregando Piano V3 na faixa Piano Cristalino"]
    assert request.response["status"] == "error"


# ------------------------------------------------------------------ capture progress

def job(rs, shown, **fields):
    fake = types.SimpleNamespace(state="armed", state_ticks=3, estimated_s=29.6,
                                 restore={"failures": [], "rollback_complete": True},
                                 script=types.SimpleNamespace(_show_status=lambda t, k="action": shown.append(t)))
    fake.__dict__.update(fields)
    fake.announce = lambda: rs._CaptureJob.announce(fake)
    return fake


def test_capture_progress_is_announced_once_per_state(rs):
    shown = []
    fake = job(rs, shown)
    for state in ("counting_in", "recording", "recording", "finishing", "restoring", "done"):
        rs._CaptureJob.set_state(fake, state)
    assert shown == ["contagem antes de gravar...", "gravando a saída do Main para medir (30 s)...",
                     "captura gravada, parando o transporte...", "restaurando o set...",
                     "captura concluída; o set voltou ao que era"]
    assert fake.state_ticks == 0


def test_capture_failure_mentions_incomplete_restore(rs):
    shown = []
    fake = job(rs, shown, restore={"failures": [{"field": "x"}], "rollback_complete": False})
    rs._CaptureJob.set_state(fake, "failed")
    assert shown == ["a captura falhou; confira o set (restauração incompleta)"]


def test_capture_announce_survives_a_missing_status_bar(rs):
    fake = job(rs, [], script=object())
    rs._CaptureJob.set_state(fake, "recording")
    assert fake.state == "recording"


def test_capture_states_carry_a_kind_for_the_strip(rs):
    kinds = []
    fake = job(rs, [], script=types.SimpleNamespace(_show_status=lambda t, k: kinds.append((k, t[:12]))))
    for state in ("counting_in", "recording", "done"):
        rs._CaptureJob.set_state(fake, state)
    assert [k for k, _ in kinds] == ["progress", "progress", "done"]
    kinds[:] = []
    for state in ("aborted", "cancelled"):
        rs._CaptureJob.set_state(fake, state)
    assert [k for k, _ in kinds] == ["fail", "done"]


# ------------------------------------------------------------------ relay to the companion's strip

SECRET = "k" + "0123456789abcdef" * 3


class FakeSocket(object):
    def __init__(self, fail=False):
        self.sent, self.blocking, self.closed, self.fail = [], None, False, fail

    def setblocking(self, flag):
        self.blocking = flag

    def sendto(self, data, address):
        if self.fail:
            raise OSError("unreachable")
        self.sent.append((data, address))

    def close(self):
        self.closed = True


def companion_dir(tmp_path, secret=SECRET, config='{"port": 9999}'):
    if secret is not None:
        (tmp_path / "secret.txt").write_text(secret + "\n", encoding="ascii")
    if config is not None:
        (tmp_path / "config.json").write_text(config, encoding="utf-8")
    return str(tmp_path)


def test_payload_is_small_json_with_the_secret(rs):
    import json
    data = rs.status_relay_payload("carregando  Piano V3\nna faixa X", "weird", SECRET)
    message = json.loads(data.decode("utf-8"))
    assert message == {"k": SECRET, "v": 1, "text": "carregando Piano V3 na faixa X", "kind": "action"}
    assert len(json.loads(rs.status_relay_payload("x" * 5000, "fail", SECRET))["text"]) == rs.STATUS_RELAY_MAX_TEXT
    assert rs.status_relay_payload("", "action", SECRET) is None
    assert rs.status_relay_payload("x", "action", "") is None


def test_target_comes_from_the_companion_install(rs, tmp_path):
    assert rs.read_status_relay_target(companion_dir(tmp_path)) == (SECRET, 9999)


@pytest.mark.parametrize("secret, config, expected", [
    (None, '{"port": 9999}', None),                       # companion not installed
    ("short", '{"port": 9999}', None),                    # not a companion secret
    (SECRET, "not json", (SECRET, 9879)),                 # broken config: default port
    (SECRET, '{"port": 80}', (SECRET, 9879)),             # privileged port refused
    (SECRET, '{"port": true}', (SECRET, 9879)),
    (SECRET, None, (SECRET, 9879)),
])
def test_target_is_strict_and_never_raises(rs, tmp_path, secret, config, expected):
    assert rs.read_status_relay_target(companion_dir(tmp_path, secret, config)) == expected


def test_relay_sends_one_datagram_to_localhost(rs, tmp_path):
    import json
    sock = FakeSocket()
    relay = rs.StatusRelay(companion_dir(tmp_path), clock=lambda: 0.0, socket_factory=lambda: sock)
    assert relay.send("dando play", "action") is True
    (data, address), = sock.sent
    assert address == ("127.0.0.1", 9999) and sock.blocking is False
    assert json.loads(data.decode("utf-8"))["text"] == "dando play"
    relay.close()
    assert sock.closed and relay.sock is None


def test_relay_rereads_the_install_after_a_while(rs, tmp_path):
    now = [0.0]
    sock = FakeSocket()
    relay = rs.StatusRelay(str(tmp_path), clock=lambda: now[0], socket_factory=lambda: sock)
    assert relay.send("antes", "action") is False          # companion not installed yet
    companion_dir(tmp_path)
    now[0] = rs.STATUS_RELAY_REFRESH_SECONDS - 1
    assert relay.send("cedo", "action") is False           # still cached
    now[0] = rs.STATUS_RELAY_REFRESH_SECONDS + 1
    assert relay.send("depois", "action") is True
    assert len(sock.sent) == 1


def test_relay_failures_stay_silent(rs, tmp_path):
    relay = rs.StatusRelay(companion_dir(tmp_path), socket_factory=lambda: FakeSocket(fail=True))
    assert relay.send("x", "action") is False

    def no_socket():
        raise OSError("no sockets")
    assert rs.StatusRelay(companion_dir(tmp_path), socket_factory=no_socket).send("x") is False


def test_show_status_feeds_the_relay_with_plain_text_and_kind(live):
    inst, shown = live
    sent = []
    inst._status_relay = types.SimpleNamespace(send=lambda text, kind: sent.append((text, kind)))
    inst._execute_command({"type": "stop_all_clips", "params": {}})
    inst._execute_command({"type": "set_track_name", "params": {"track_index": 99, "name": "X"}})
    assert sent == [("parando todos os clips", "action"), ("renomeando a faixa 100 para X", "action"),
                    ("falhou: renomeando a faixa 100 para X", "fail")]


def test_instances_built_for_tests_never_reach_the_real_companion(live):
    inst, _ = live
    assert getattr(inst, "_status_relay", None) is None
