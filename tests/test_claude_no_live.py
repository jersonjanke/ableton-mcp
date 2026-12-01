"""tools/claude_no_live: pure logic of the companion and the generated Max for Live device."""

import base64
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "claude_no_live"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"claude_no_live_{name}_under_test", TOOL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def cnl():
    return _load("companion")


@pytest.fixture(scope="module")
def dev():
    return _load("device")


# ------------------------------------------------------------------ config and commands
def test_config_keeps_defaults_and_ignores_unknown_keys(cnl):
    cfg = cnl.merged_config({"width_fraction": 0.4, "evil": 1, "rects": "x"})
    assert cfg["width_fraction"] == 0.4 and "evil" not in cfg and cfg["rects"] == {}
    assert cnl.DEFAULTS["rects"] == {}


def test_session_runs_claude_with_the_user_profile_flags_inside_powershell(cnl):
    argv = cnl.session_argv(cnl.merged_config({}), Path(r"C:\base"))
    assert argv[:4] == ["powershell.exe", "-NoLogo", "-NoExit", "-EncodedCommand"]
    command = base64.b64decode(argv[4]).decode("utf-16-le")
    assert command.startswith("& 'claude' '--dangerously-skip-permissions' '--remote-control' 'Claude no Live'")
    assert "'--mcp-config' 'C:\\base\\mcp-live.json'" in command
    assert "'--append-system-prompt-file' 'C:\\base\\session-prompt.md'" in command


def test_skill_preamble_drops_frontmatter_and_states_the_base_dir(cnl):
    text = "---\nname: ableton-live\ndescription: x\n---\n\n# Especialista\nLeia `references/plugins.md`.\n"
    out = cnl.skill_preamble("ableton-live", Path(r"C:\skills\ableton-live"), text)
    assert out.startswith("# Skill `ableton-live` (já carregada nesta sessão)")
    assert "Base directory for this skill: C:\\skills\\ableton-live" in out
    assert "name: ableton-live" not in out and "# Especialista" in out and "references/plugins.md" in out


def test_session_prompt_has_his_text_and_the_current_skill(cnl, tmp_path):
    base, skills = tmp_path / "base", tmp_path / "skills"
    (skills / "ableton-live").mkdir(parents=True)
    base.mkdir()
    (base / "prompt-live.md").write_text("Texto dele.", encoding="utf-8")
    (skills / "ableton-live" / "SKILL.md").write_text("---\nname: ableton-live\n---\nVersão 1\n", encoding="utf-8")
    cfg = cnl.merged_config({})
    out = cnl.compose_session_prompt(base, cfg, skills_root=skills)
    assert out == base / "session-prompt.md"
    text = out.read_text(encoding="utf-8")
    assert text.startswith("Texto dele.") and "Versão 1" in text
    # A skill update is picked up by the next session.
    (skills / "ableton-live" / "SKILL.md").write_text("---\nname: ableton-live\n---\nVersão 2\n", encoding="utf-8")
    assert "Versão 2" in cnl.compose_session_prompt(base, cfg, skills_root=skills).read_text(encoding="utf-8")
    # No skill configured (or missing): only his text.
    only = cnl.compose_session_prompt(base, cnl.merged_config({"preload_skill": ""}), skills_root=skills)
    assert only.read_text(encoding="utf-8").strip() == "Texto dele."


def test_powershell_quoting(cnl):
    assert cnl.ps_quote("it's") == "'it''s'"


def test_plan_b_window_runs_the_attach_client(cnl):
    args = cnl.wt_args(cnl.merged_config({}), Path(r"C:\v\python.exe"), Path(r"C:\a\attach.py"))
    assert args[:4] == ["wt.exe", "-w", "claude-no-live", "new-tab"]
    assert args[args.index("--title") + 1] == "Claude no Live"
    assert args[-3:] == [r"C:\v\python.exe", "-I", r"C:\a\attach.py"]
    assert ";" not in " ".join(args)  # wt splits commands on ';'


def test_child_env_drops_the_parent_claude_session(cnl):
    env = cnl.child_env({"PATH": "x", "CLAUDECODE": "1", "CLAUDE_CODE_MESSAGING_TOKEN": "secret"})
    assert env["PATH"] == "x" and "CLAUDECODE" not in env and "CLAUDE_CODE_MESSAGING_TOKEN" not in env


# ------------------------------------------------------------------ request guards
def test_guards(cnl):
    assert cnl.key_ok("kabc", "kabc") and not cnl.key_ok("kabd", "kabc")
    assert not cnl.key_ok("", "") and not cnl.key_ok(None, "kabc")
    assert cnl.host_ok("127.0.0.1:9879", 9879) and cnl.host_ok("localhost:9879", 9879)
    assert not cnl.host_ok("evil.example:9879", 9879) and not cnl.host_ok(None, 9879)
    assert cnl.origin_ok(None, 9879)  # native client (plan B)
    assert cnl.origin_ok("http://127.0.0.1:9879", 9879)
    assert not cnl.origin_ok("https://evil.example", 9879) and not cnl.origin_ok("null", 9879)


def test_secret_is_created_once_and_starts_with_a_letter(cnl, tmp_path):
    first = cnl.ensure_secret(tmp_path)
    assert first[0] == "k" and len(first) == 49
    assert cnl.ensure_secret(tmp_path) == first
    (tmp_path / "secret.txt").write_text("1234")
    assert cnl.ensure_secret(tmp_path) != "1234"


# ------------------------------------------------------------------ windows
def test_default_rect_and_memory_per_kind_and_screen(cnl):
    tv, ultrawide = (0, 0, 3840, 2160), (0, 0, 3440, 1440)
    assert cnl.default_rect((0, 0, 3840, 2088), 0.32) == [2611, 0, 1229, 2088]
    cfg = cnl.merged_config({"rects": {"device@3840x2160": [100, 100, 1200, 1800]}})
    assert cnl.choose_rect(cfg, "device", tv, (0, 0, 3840, 2088)) == [100, 100, 1200, 1800]
    assert cnl.choose_rect(cfg, "wt", tv, (0, 0, 3840, 2088)) == [2611, 0, 1229, 2088]
    assert cnl.choose_rect(cfg, "device", ultrawide, (0, 0, 3440, 1400)) == cnl.default_rect((0, 0, 3440, 1400), 0.32)
    assert not cnl.rect_fits([3700, 100, 1200, 1800], tv) and not cnl.rect_fits([1, 2, 3], tv)


def test_topmost_only_while_live_or_the_terminal_is_active(cnl):
    assert cnl.wants_topmost(99, 42, 7, 42) and cnl.wants_topmost(7, 1, 7, 42)
    assert not cnl.wants_topmost(99, 5, 7, 42) and not cnl.wants_topmost(0, 0, 7, 42)


@pytest.mark.parametrize("kwargs, expected", [
    (dict(live_ready_for=30, device_present=True, device_absent_for=0, wt_open=True, dismissed=False), "close"),
    (dict(live_ready_for=30, device_present=True, device_absent_for=0, wt_open=False, dismissed=False), None),
    (dict(live_ready_for=None, device_present=False, device_absent_for=99, wt_open=False, dismissed=False), None),
    (dict(live_ready_for=2, device_present=False, device_absent_for=99, wt_open=False, dismissed=False), None),
    (dict(live_ready_for=9, device_present=False, device_absent_for=2, wt_open=False, dismissed=False), None),
    (dict(live_ready_for=9, device_present=False, device_absent_for=9, wt_open=False, dismissed=False), "open"),
    (dict(live_ready_for=9, device_present=False, device_absent_for=9, wt_open=True, dismissed=False), None),
    (dict(live_ready_for=9, device_present=False, device_absent_for=9, wt_open=False, dismissed=True), None),
])
def test_plan_b_rule(cnl, kwargs, expected):
    assert cnl.plan_b_action(**kwargs, grace=6.0) == expected


def test_ring_buffer_keeps_the_newest_output(cnl):
    ring = cnl.RingBuffer(10)
    ring.append("abcdef")
    ring.append("ghijkl")
    assert ring.text() == "ghijkl"
    ring.append("x" * 25)
    assert ring.text() == "x" * 10 and ring.size == 10
    ring.clear()
    assert ring.text() == ""


# ------------------------------------------------------------------ Lessons panel detection
GAP, BORDER, INSIDE, FRAME = (42, 42, 42), (117, 117, 117), (54, 54, 54), (0, 0, 0)


def _live_capture(w=1000, h=600, lessons=True, focused=False):
    """Synthetic BGRA capture shaped like Live 12.2 at 4K (measured 01/12/2026):
    [main area | gap 20 px | Lessons panel | gap | frame]. The focused panel gets a light outline
    (4 px + 1 px anti-aliasing) drawn inside the gap; the panel itself starts at the same place."""
    def col_color(x, y):
        if x >= 920:
            return FRAME
        if not lessons:
            if x >= 900:
                return GAP
            return (60 + (y % 7), 60, 60) if y > 30 else GAP
        if y < 40 or y > 560:
            return GAP if x >= 495 else (60 + (y % 5), 60, 60)
        if x < 495:
            return (60 + (y % 5), 60 + (x % 3), 60)          # Live's main area: not uniform
        if 495 <= x <= 514 or 905 <= x <= 919:
            if focused and (x == 510 or x == 909):
                return (87, 87, 87)                         # anti-aliasing of the outline
            if focused and (511 <= x <= 514 or 905 <= x <= 908):
                return BORDER                               # focus outline inside the gap
            return GAP
        if 40 <= y <= 60:                                   # title bar "Live 12 Lessons"
            return (200, 200, 200) if 530 <= x <= 620 and y % 3 == 0 else (70, 70, 70)
        return INSIDE if (y // 20) % 3 else (33, 33, 33)     # lessons content
    px = bytearray(w * h * 4)
    for y in range(h):
        for x in range(w):
            r, g, b = col_color(x, y)
            i = (y * w + x) * 4
            px[i:i + 4] = bytes((b, g, r, 255))
    return bytes(px), w, h


def test_finds_the_lessons_panel(cnl):
    assert cnl.find_lesson_panel(*_live_capture()) == (515, 40, 390, 521)


def test_focus_outline_moves_the_edges_only_a_little(cnl):
    unfocused = cnl.find_lesson_panel(*_live_capture())
    focused = cnl.find_lesson_panel(*_live_capture(focused=True))
    assert focused == (510, 40, 400, 521)
    assert cnl.Companion.close_enough(list(focused), list(unfocused), cnl.LESSON_TOLERANCE)
    assert not cnl.Companion.close_enough([0, 0, 100, 100], [20, 0, 100, 100], cnl.LESSON_TOLERANCE)
    assert cnl.Companion.close_enough(None, None) and not cnl.Companion.close_enough(None, [0, 0, 1, 1])


def test_terminal_starts_below_the_panel_title_bar(cnl):
    for focused in (False, True):
        px, w, h = _live_capture(focused=focused)
        rect = cnl.find_lesson_panel(px, w, h)
        assert cnl.find_content_top(px, w, h, rect) == 61      # bar = rows 40..60, X stays clickable


@pytest.mark.parametrize("kwargs, expected", [
    # panel there: show it when he wants it
    (dict(visible=True, lesson=True, lost=False, seen=True, checked=True, live_front=True, since_attempt=99), (True, True, False)),
    (dict(visible=False, lesson=True, lost=False, seen=True, checked=True, live_front=True, since_attempt=99), (False, False, False)),
    # he closed Help (confirmed): terminal off, Help is not reopened behind his back
    (dict(visible=True, lesson=False, lost=True, seen=True, checked=True, live_front=True, since_attempt=99), (False, False, False)),
    # first miss after it was seen: hide, wait for the confirmation, do not reopen
    (dict(visible=True, lesson=False, lost=False, seen=True, checked=True, live_front=True, since_attempt=99), (False, True, False)),
    # Help closed when Live opened, or Ctrl+Alt+C after closing it: reopen Help
    (dict(visible=True, lesson=False, lost=False, seen=False, checked=True, live_front=True, since_attempt=99), (False, True, True)),
    # ...but only after a real detection, with Live in front, and not more than every 5 s
    (dict(visible=True, lesson=False, lost=False, seen=False, checked=False, live_front=True, since_attempt=99), (False, True, False)),
    (dict(visible=True, lesson=False, lost=False, seen=False, checked=True, live_front=False, since_attempt=99), (False, True, False)),
    (dict(visible=True, lesson=False, lost=False, seen=False, checked=True, live_front=True, since_attempt=1), (False, True, False)),
    (dict(visible=False, lesson=False, lost=False, seen=False, checked=True, live_front=True, since_attempt=99), (False, False, False)),
])
def test_lessons_decision(cnl, kwargs, expected):
    assert cnl.lessons_decision(**kwargs) == expected


def test_no_panel_when_lessons_is_closed(cnl):
    assert cnl.find_lesson_panel(*_live_capture(lessons=False)) is None


def test_rejects_tiny_or_broken_captures(cnl):
    assert cnl.find_lesson_panel(b"", 0, 0) is None
    assert cnl.find_lesson_panel(bytes(300 * 300 * 4), 300, 300) is None   # all black


# ------------------------------------------------------------------ device
def _all_patchers(patcher):
    yield patcher
    for b in patcher["boxes"]:
        if "patcher" in b["box"]:
            yield from _all_patchers(b["box"]["patcher"])


def test_device_patch_is_well_formed(dev):
    doc = dev.build(secret_file=Path("C:/Users/u/AppData/Local/x/secret.txt"), port=9879)
    for patcher in _all_patchers(doc["patcher"]):
        boxes = {b["box"]["id"]: b["box"] for b in patcher["boxes"]}
        for line in patcher["lines"]:
            src, out = line["patchline"]["source"]
            dst, inlet = line["patchline"]["destination"]
            assert out < boxes[src]["numoutlets"], line
            assert inlet < boxes[dst]["numinlets"], line


def test_device_reads_the_secret_at_load_and_holds_none(dev):
    doc = dev.build(secret_file=Path("C:/Users/u/AppData/Local/x/secret.txt"), port=9879)
    texts = [b["box"].get("text", "") for p in _all_patchers(doc["patcher"]) for b in p["boxes"]]
    assert "read C:/Users/u/AppData/Local/x/secret.txt" in texts
    assert "sprintf url http://127.0.0.1:9879/?k=%s&view=status" in texts
    assert "sprintf url http://127.0.0.1:9879/?k=%s&view=terminal" in texts
    assert "sprintf get http://127.0.0.1:9879/presence?k=%s" in texts
    window = next(b["box"]["patcher"] for b in doc["patcher"]["boxes"] if "patcher" in b["box"])
    assert window["title"] == "Claude no Live"
    jweb = next(b["box"] for b in window["boxes"] if b["box"]["maxclass"] == "jweb")
    assert jweb["rendermode"] == 1  # onscreen: keys stay in the page (spike, 01/12/2026)
    window_texts = [b["box"].get("text", "") for b in window["boxes"]]
    assert any(t.startswith("window notitle") and "window exec" in t for t in window_texts)


def test_terminal_button_toggles_the_window(dev):
    doc = dev.build(secret_file=Path("C:/x/secret.txt"), port=9879)
    boxes = {b["box"]["id"]: b["box"] for b in doc["patcher"]["boxes"]}
    toggle = next(b for b in boxes.values() if b.get("maxclass") == "live.text" and b["text"] == "Terminal")
    assert toggle["mode"] == 1
    sel = next(b for b in boxes.values() if b.get("text") == "sel 1 0")
    links = {(l["patchline"]["source"][0], l["patchline"]["source"][1], l["patchline"]["destination"][0])
             for l in doc["patcher"]["lines"]}
    assert (toggle["id"], 0, sel["id"]) in links
    # Off hides the window through the companion; "close" from Max would kill the jweb's browser.
    assert not any(b.get("text") == "close" for b in boxes.values())
    status = next(b for b in boxes.values() if b.get("maxclass") == "jweb")
    off = next(b for b in boxes.values() if b.get("text") == "terminal 0")
    on = next(b for b in boxes.values() if b.get("text") == "terminal 1")
    assert (sel["id"], 1, off["id"]) in links and (off["id"], 0, status["id"]) in links
    assert (sel["id"], 0, on["id"]) in links and (on["id"], 0, status["id"]) in links
    # The companion's state comes back to the button as "set" (display only, no output, no loop).
    route = next(b for b in boxes.values() if b.get("text") == "route terminalstate")
    assert (status["id"], 0, route["id"]) in links
    setter = next(b["id"] for b in boxes.values() if b.get("text") == "prepend set"
                  and (route["id"], 0, b["id"]) in links)
    assert (setter, 0, toggle["id"]) in links


def test_device_refuses_a_secret_path_with_spaces(dev):
    with pytest.raises(ValueError):
        dev.build(secret_file=Path("C:/Users/a b/secret.txt"), port=9879)


def test_amxd_roundtrip(dev, tmp_path):
    doc = dev.build(secret_file=Path("C:/x/secret.txt"), port=9879)
    path = tmp_path / "d.amxd"
    dev.write_amxd(path, doc)
    raw = path.read_bytes()
    assert raw[:12] == b"ampf\x04\x00\x00\x00aaaa" and raw.endswith(b"\n\x00")
    assert dev.read_amxd(path) == doc
