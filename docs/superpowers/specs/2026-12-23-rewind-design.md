# !rewind — design (2026-12-23)

## Intent

Add `!rewind` (also `;rewind`, slash) to the music cog: restart the currently playing track from the beginning, leaving the queue exactly as it is. Works even when the queue is empty (just restarts the current track).

Approved in conversation 2026-12-23.

## Mechanism

- `GuildPlayer.rewind() -> Track | None`: captures `self.current`, sets `self._rewind = current`, calls `self.vc.stop()` if a voice client exists. Returns the track (or `None` if nothing is playing).
- The existing `after` → `_after` → `_advance` path runs on stop. `_advance` checks `self._rewind` first: if set, it re-plays that track via `play_track(track, announce=False)`, clears the flag, and returns without popping the queue. The generation counter still guards late callbacks.
- Refactor: extract the "play this specific track" logic out of `play_next` into `play_track(track, *, announce)`. `play_next` becomes pop-then-`play_track`. This keeps one playback path.
- Edge case: `_rewind` is checked before the "stream died within MIN_PLAY_SECONDS" warning, so rewinding a track that just started does not emit a false warning.

## Command

`@commands.hybrid_command(name="rewind")`, `@commands.guild_only()`, via `self._control_player(ctx)` (same guard as skip/pause: must be in the bot's voice channel). Nothing playing → `UserError("Nothing is playing.")`. Success → `ctx.send(f"⏪ Rewound {track.line}")`.

## Tests

- Command level: `!rewind` with nothing playing → "⚠️ I'm not playing anything."; with a current track set → "⏪ Rewound {line}" and `player._rewind` is that track, queue untouched.
- Unit: `GuildPlayer.rewind()` sets `_rewind` and calls `vc.stop()`; `_advance` with `_rewind` set re-plays via `play_track` and does not call `play_next` (queue intact).

## Non-goals

- Seek to a timestamp, loop/repeat, shuffle. Rewind is strictly "restart current, queue untouched."
