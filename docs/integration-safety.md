# Integration safety and compatibility

The Remote Script enforces safety for direct TCP callers as well as MCP tools.
It reads `ABLETON_MCP_SAFETY_CONFIG`, or `~/.config/ableton-mcp/safety.json`, on each command. There is no tool that changes this policy.

Configuration accepts only `read_only` (a JSON boolean), `allow` and `saved_set_allow` (objects mapping delete/playback/mixer/routing/structure/edit/undo to JSON booleans), and `deny_commands`/`allow_commands` (lists of known command names). Unknown fields, strings instead of booleans, and strings instead of lists are errors. A malformed configuration or missing explicitly configured file refuses every mutation. Read commands remain available for diagnosis. Denials and disabled categories always win; an allow_commands entry never overrides false.

Without a configuration file, deletion is disabled, other categories are enabled, and deletion in saved or unknown sets is disabled. Enabling deletion requires `allow.delete: true`; saved-set deletion additionally requires `saved_set_allow.delete: true`. Existing public signatures are retained; destructive commands now honor this policy.

New guarded writes use opaque IDs from `get_target_identity` or feature read responses. IDs are local to one script instance, bounded to 4096 retained objects and invalidated on script shutdown. Re-read after an identity mismatch or eviction. Names and indices alone are insufficient for these writes. Live proxy equality is used rather than Python wrapper identity.

Batched setters preflight every field and snapshot before writing, use tolerance for numeric readback, and report rollback failures explicitly. Live does not guarantee transactional property writes; an error with `rollback_complete: false` requires inspecting the set before further edits. Automation replacement, warp/loop writes and render/resampling remain deferred.

Modern MIDI additions validate at most 10000 notes before mutation, accept velocity 0..127, and preserve supported extended values. New notes receive new host IDs; existing note IDs are not reused by additive writes. Legacy writes report unsupported fields. Clip-type support is detected at runtime. Offline compatibility tests are not a claim of verification on any particular Live version.

## Batches and undo history

`batch_commands` runs 1..64 entries (`{"type", "params"}`) in one request and one undo step. Before any entry runs, every entry must name a batchable command, pass the current safety policy (each entry is checked under its own category; `edit_structure` by action) and have statically valid params: required and unknown fields, types, ranges and note specs, with at most 100000 notes per batch. One invalid entry rejects the batch and nothing executes. Live state (an empty slot, a stale identity) is only checked when the entry runs, because earlier entries may create it. Reads, playback/transport, browser loads, routing, audio import, `undo`/`redo` and nested batches are not batchable.

Entries run in order inside the undo step that `_execute_command` opens for the batch; they never open their own. Synchronous entries complete in the tick they run in. Verified writes (`set_tempo`, `set_song_settings`, `set_track_mixer`, `set_device_parameter_value`, `modify_notes`, `edit_structure`) settle on a later display tick and are polled exactly as a lone deferred command is, while the batch keeps the undo step open; each costs about one tick. The batch uses the long request timeout (60 s in the script, 65 s in the server).

A failed entry stops the batch (`stop_on_error`, default true); with `stop_on_error: false` the batch continues, except after a failure whose rollback is incomplete or whose outcome is unknown. Completed entries are not rolled back automatically: each entry keeps its own guarantees (validate-before-write, verified rollback), and the report lists `applied`, `failed` and `not_run` indices and whether one undo reverts the batch. When nothing changed, the report says not to call undo, since it would revert an earlier, unrelated action. A cancelled or timed-out batch lets its waiting entry restore itself and closes the undo step; inspect the set before retrying.

`undo` and `redo` revert or reapply Live's top history entry, whoever made it. They are refused while recording (Arrangement Record, Session Record or a playing clip slot that is recording), when the recording state cannot be read, when `Song.can_undo`/`can_redo` is false or unavailable, and when the `undo` safety category is disabled. They never open an undo step themselves. `get_undo_state` reports those flags.
