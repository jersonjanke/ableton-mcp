"""Focused tools; every command is explicitly registered and capability-gated."""
import asyncio
import json
from typing import Any
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError

TOOL_DESCRIPTIONS = {
    "get_transport": (False, "Read transport and runtime-supported song settings. Unsupported properties return null with explanation. No version assumption."),
    "set_song_settings": (True, "Validated song settings: tempo (20..999), signature_numerator (1..99), signature_denominator (1,2,4,8,16), metronome/overdub/arrangement_overdub/scale_mode booleans, groove_amount (0..1.31), swing_amount (0..1), root_note (0..11). Every property is preflighted. Loop/warp and recording writes are excluded."),
    "jump_to_cue": (True, "Seek to an identified locator while stopped. params: cue_index,cue_id from get_locators. Refuses stale identities; verifies playhead after a tick."),
    "stop_all_clips": (True, "Request stopping all clips. Returns stop_requested, without claiming quantized stops have completed."),
    "get_tracks_overview": (False, "Compact bounded track summary preserving group-track arm safety. params: limit (1..128). Counts indicate truncation."),
    "check_arrangement_sync": (False, "Read-only bounded beat-grid/gap/overlap check across Arrangement clips. params: bar_beats (finite >0, max128). Yields between tracks; in_sync is null if inspection is incomplete. Never moves notes or clips."),
    "search_browser": (False, "Bounded yielding browser search. params: query, optional category, max_results (1..100), max_nodes (1..1500), max_depth (0..12), max_ms (10..5000). Returns truncation reason and unavailable categories; does not load or batch mutations."),
    "get_notes": (False, "Read bounded notes and stable note IDs from an explicitly addressed MIDI clip. params: track_index, location (session|arrangement), clip_index. Returns clip target_id for guarded edits. Requires extended host API."),
    "modify_notes": (True, "Modify notes in place by note_id, preserving extended metadata. params: track_index,target_id (track),location (session|arrangement),clip_index,clip_id and notes [{note_id, changed fields}]. All edits preflight before apply; stale IDs and unsupported hosts fail closed. Never replaces clips or envelopes."),
    "get_device_chain": (False, "Read bounded nested devices/parameters/rack chains and identities. params: track_index, track_type. Paths alternate device/chain indices; use returned IDs for writes."),
    "set_device_parameter_value": (True, "Guarded parameter write. params: track_index,track_type,target_id,device_path (list),device_id,parameter_index,parameter_id, and exactly one value or display_value (e.g. 1 kHz, 250 ms). Discovery/conversion never changes parameters; ambiguous display mappings fail."),
    "get_rack": (False, "Read a rack and bounded nested chains/parameters. params: track_index,track_type,device_path."),
    "set_rack_chain": (True, "Guarded rack chain controls. params: track_index,track_type,target_id,device_path,device_id,chain_index,chain_id and mute/solo booleans or volume/panning values."),
    "get_simpler": (False, "Read supported Simpler controls. params: track_index,track_type,device_path. Other device classes are rejected."),
    "edit_simpler": (True, "Guarded Simpler control edit. params: track_index,track_type,target_id,device_path,device_id and voices (1..32), retrigger (boolean), playback_mode (0..2). Sample replacement/warp editing is deferred."),
    "move_device": (True, "Guarded move of a top-level device to a position in its own track's chain (e.g. Tuner before the amp). params: track_index, track_type (track|return|master), target_id (track) and device_id from get_device_chain, device_path [i] or device_index, position (final index, 0 = first .. chain length - 1), optional expected_class/expected_track_name. Uses Song.move_device and checks the final index by identity right after the move (inside a batch, a failed move stops the batch before the next entry) and again on the next tick; if Live keeps or puts the device elsewhere (it keeps MIDI effects before the instrument and audio effects after it) the device is moved back and the call fails. Returns the new chain (position, name, class_name, device_id). Moving inside, into or out of racks is refused. To load a device straight at a position use load_instrument_or_effect with position."),
    "delete_device": (True, "Guarded device removal. params: track_index, track_type (track|return|master), target_id and device_id from get_device_chain, device_path (or device_index), optional expected_class. Removes exactly one device, also inside rack chains, verifies it is gone on the next tick and returns the remaining devices of that chain. Deletion is disabled by default (safety policy category delete)."),
    "get_structure": (False, "Read bounded tracks/scenes with stable target IDs. params: limit (1..128). Read slot/clip identities using get_target_identity."),
    "edit_structure": (True, "Guarded structural edit. params.action: create_track/create_scene/duplicate_track/duplicate_scene/duplicate_clip/delete_track/delete_scene/delete_clip/rename_track/rename_scene/rename_clip. Track edits need track_index,target_id; scene edits scene_index,scene_id; clip edits also clip_index,clip_id. duplicate_clip also requires destination_index,destination_slot_id for an empty slot. Creation appends only; create_track accepts kind midi|audio, optional name and MIDI clip_length. Deletion is disabled by default. No arbitrary LOM properties."),
    "get_track_routing": (False, "Read current/available audio or MIDI routing names. params: track_index, track_type. Unsupported routes are reported explicitly."),
    "set_track_routing": (True, "Guarded routing edit. params: track_index, track_type, target_id, input_type/input_channel/output_type/output_channel (exact available names). Type and dependent channel changes require separate calls with an intervening read; unsafe compound requests fail before any write."),
    "get_mixer_state": (False, "Read one track/return/master mixer and its target_id. params: track_index (default 0), track_type (track|return|master). Pan and dB displays are separate; silence is JSON null plus silence=true."),
    "set_track_mixer": (True, "Guarded mixer edit. params: track_index, track_type, target_id from get_mixer_state; volume (parameter units) OR volume_db (number or 'silence'), panning, sends (index strings to values), mute/solo/arm booleans, optional exclusive_solo. Every field is preflighted; failures report rollback status."),
    "lom_probe": (False, "Developer tool: read-only Live Object Model introspection. params: path (default 'song'; roots song|application, then .attribute and [index] only, e.g. song.tracks[0].devices[1], song.view, application.browser; names starting with _ and methods are refused), include_values (JSON boolean, default false), max_items (1..2000, default 1000), max_ms (10..5000), doc_chars (0..1000, default 300). Returns the object's class/MRO, public dir() names split into callable / non_callable / nested_types (no getter runs, nothing is called) and the Live version. include_values reads non-callable properties only (primitives as values, sequences as lengths, objects as class names, failing getters as errors) and adds truncated docstrings of the callables (signatures; never called)."),
    "lom_check_apis": (False, "Developer tool: read-only check of which Live APIs this host exposes (Song.move_device, Track.delete_device/create_midi_clip/take_lanes/insert_device, PluginDevice.presets/selected_preset_index, Browser.colors/preview_item, Clip.automation_envelope, Song.capture_midi/tap_tempo/undo/redo/is_modified, capture APIs such as ClipSlot.fire, Song.record_mode/start_time/back_to_arranger/count_in_duration, Clip.file_path/sample_length/is_recording, and more). Static attribute lookup on live objects found by a bounded scan and on Live.<Module>.<Class>; nothing is called or read from the checked attributes. Each existing method/property carries its truncated docstring (signature). input_routing lists the first audio track's input routing names and whether one contains Resampling. params: optional extra_checks ['Owner.attribute'] (owners: Application, Application.View, Browser, Song, Song.View, Track, Track.View, ClipSlot, Clip, PluginDevice, RackDevice), max_nodes (1..8192), max_ms (10..5000), doc_chars (0..1000, default 300)."),
}

# Mirrors of Remote Script limits (tests keep them equal), checked here so an
# oversized batch is refused before megabytes go over the socket.
BATCH_MAX_COMMANDS = 64
MAX_REQUEST_BYTES = 16 * 1024 * 1024

# Batch and undo-history tools take named arguments instead of a params object.
HISTORY_TOOL_DESCRIPTIONS = {
    "batch_commands": (True, (
        "Run several edits in ONE round-trip: every entry's change is applied in one Live display tick, "
        "inside one begin/end undo pair. Live usually keeps such a batch as a single undo step, but that "
        "depends on Live and is not verified: the result reports single_tick, expected_undo_steps (null when "
        "unknown) and advice; check get_undo_state or Live's Edit menu before relying on one undo. "
        "commands: 1..64 entries [{\"type\": <command>, \"params\": {...}}] with the same params as the "
        "single command. Batchable: create_midi_track, create_audio_track, set_track_name, create_clip, "
        "add_notes_to_clip, clear_notes_from_clip, set_clip_name, set_arrangement_clip_name, delete_clip, "
        "duplicate_session_clip_to_arrangement (alias duplicate_to_arrangement), set_device_parameter, and "
        "verified writes whose readback check runs on a later tick: set_tempo, set_song_settings, "
        "set_track_mixer (no exclusive_solo), set_device_parameter_value, modify_notes, edit_structure, "
        "move_device, delete_device (each device moved or deleted once per batch). Later "
        "entries see what earlier ones created (new track, new clip). Indices and identities are required "
        "explicitly (no track_index defaults). Not batchable: reads, playback/transport, browser loads, routing, "
        "audio import, undo/redo, nested batches. Before anything runs every entry is checked (known command, "
        "safety policy, field types/ranges, note specs, at most 100000 notes; two verified writes to one target "
        "are refused); one invalid entry rejects the batch with nothing executed. Do not write one property twice "
        "in a batch through different commands. Live state (empty slot, stale identity) is checked when the "
        "entry runs. stop_on_error (default true) stops at the first failing entry; with false it continues, "
        "except after an incomplete rollback or unknown outcome. A verified write that fails its later check is "
        "rolled back on that later tick (possibly a separate undo step); entries after it stay applied. Completed "
        "entries are never rolled back automatically: the result lists ok/error/not_run per entry with a short "
        "summary and the applied indices. If it times out (60 s), entries stay applied; inspect the set.")),
    "undo": (True, (
        "Undo Live's most recent undo-history entry, whoever made it (a batch_commands call is usually one entry, see its expected_undo_steps; "
        "your own edits in Live count too). Refused while recording (Arrangement Record, Session Record or "
        "a recording clip slot), when the recording state cannot be read, and when there is nothing to undo. "
        "Returns can_undo/can_redo read on the next tick; confirmed=true when redo became available.")),
    "redo": (True, (
        "Redo the most recently undone entry in Live. Same refusals as undo (recording, unknown state, nothing "
        "to redo). Returns can_undo/can_redo read on the next tick; confirmed=true when undo became available.")),
    "get_undo_state": (False, (
        "Read can_undo/can_redo and the recording state that gates undo/redo: record_mode (Arrangement Record), "
        "session_record, recording_tracks (tracks whose playing slot is recording) and recording "
        "(null when unknown). Unreadable properties are null and listed under unavailable.")),
}


def _error_text(error, detailed=False):
    """ToolError text; batch failures keep their per-entry report."""
    text = str(error)
    details = (getattr(error, "error", None) or {}).get("details") if detailed else None
    if details:
        text += "\nDetails: " + json.dumps(details, allow_nan=False, separators=(",", ":"), default=str)
    return text


def register_tools(mcp, get_connection):
    async def call(command, params, detailed=False):
        from .script_handshake import require_capability
        # Ensure initial connection/handshake before checking advertised support.
        connection = get_connection()
        missing = require_capability(command)
        if missing:
            raise ToolError(missing)
        try:
            # Socket IO may wait for several host ticks; keep the event loop free.
            result = await asyncio.to_thread(connection.send_command, command, params)
            return json.dumps(result, allow_nan=False)
        except Exception as error:
            raise ToolError(_error_text(error, detailed)) from error

    def make_tool(command):
        async def tool(ctx: Context, params: dict[str, Any]) -> str:
            return await call(command, params)
        return tool
    for command, (modifying, description) in TOOL_DESCRIPTIONS.items():
        tool = make_tool(command)
        tool.__name__ = command
        mcp.tool(name=command, description=description)(tool)

    async def batch_commands(ctx: Context, commands: list[dict[str, Any]], stop_on_error: bool = True) -> str:
        if not isinstance(commands, list) or not 1 <= len(commands) <= BATCH_MAX_COMMANDS:
            raise ToolError("commands must be a list of 1..%d entries" % BATCH_MAX_COMMANDS)
        params = {"commands": commands, "stop_on_error": stop_on_error}
        size = len(json.dumps({"type": "batch_commands", "params": params}).encode("utf-8"))
        if size > MAX_REQUEST_BYTES:
            raise ToolError("Batch request is %.1f MiB; the Remote Script accepts at most %d MiB per request. "
                            "Split it into smaller batches; nothing was sent." % (size / 2.0 ** 20, MAX_REQUEST_BYTES // 2 ** 20))
        return await call("batch_commands", params, detailed=True)

    async def undo(ctx: Context) -> str:
        return await call("undo", {})

    async def redo(ctx: Context) -> str:
        return await call("redo", {})

    async def get_undo_state(ctx: Context) -> str:
        return await call("get_undo_state", {})

    for tool in (batch_commands, undo, redo, get_undo_state):
        mcp.tool(name=tool.__name__, description=HISTORY_TOOL_DESCRIPTIONS[tool.__name__][1])(tool)
