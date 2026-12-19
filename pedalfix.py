import mido
import os
import math
import argparse
from bisect import bisect_right


def build_tempo_map(mid):
    tempo_events = []

    for track in mid.tracks:
        abs_tick = 0
        for msg in track:
            abs_tick += msg.time
            if msg.type == 'set_tempo':
                tempo_events.append((abs_tick, msg.tempo))

    tempo_events.sort(key=lambda item: item[0])

    # MIDI default tempo: 500000 microseconds/beat (120 BPM).
    segments = []
    current_tempo = 500000
    current_start = 0

    for tick, tempo in tempo_events:
        if tick == current_start:
            current_tempo = tempo
        else:
            segments.append((current_start, current_tempo))
            current_start = tick
            current_tempo = tempo

    segments.append((current_start, current_tempo))
    starts = [tick for tick, _ in segments]

    return segments, starts


def tempo_at_tick(tick, segments, starts):
    index = bisect_right(starts, tick) - 1
    if index < 0:
        return 500000
    return segments[index][1]


def seconds_between_ticks(start_tick, end_tick, ticks_per_beat, segments, starts):
    if end_tick <= start_tick:
        return 0.0

    total_seconds = 0.0
    current_tick = start_tick

    while current_tick < end_tick:
        idx = bisect_right(starts, current_tick) - 1
        if idx < 0:
            idx = 0

        segment_start, tempo = segments[idx]
        if idx + 1 < len(segments):
            next_change = segments[idx + 1][0]
        else:
            next_change = end_tick

        segment_end = min(end_tick, next_change)
        ticks_in_segment = segment_end - current_tick

        total_seconds += (ticks_in_segment * tempo) / (1_000_000.0 * ticks_per_beat)
        current_tick = segment_end

    return total_seconds


def seconds_to_ticks(seconds, tempo, ticks_per_beat):
    if seconds <= 0:
        return 0
    return math.ceil((seconds * 1_000_000.0 * ticks_per_beat) / tempo)


def tick_after_seconds(start_tick, target_seconds, ticks_per_beat, segments, starts):
    if target_seconds <= 1e-12:
        return start_tick

    remaining = target_seconds
    current_tick = start_tick

    while remaining > 1e-12:
        idx = bisect_right(starts, current_tick) - 1
        if idx < 0:
            idx = 0

        _, tempo = segments[idx]
        if idx + 1 < len(segments):
            next_change = segments[idx + 1][0]
            seg_ticks = next_change - current_tick
            seg_seconds = (seg_ticks * tempo) / (1_000_000.0 * ticks_per_beat)
            if seg_seconds < remaining:
                remaining -= seg_seconds
                current_tick = next_change
                continue

        needed_ticks = seconds_to_ticks(remaining, tempo, ticks_per_beat)
        return current_tick + needed_ticks

    return current_tick


def tick_before_seconds(end_tick, target_seconds, ticks_per_beat, segments, starts):
    if target_seconds <= 1e-12 or end_tick <= 0:
        return end_tick

    remaining = target_seconds
    current_tick = end_tick

    while remaining > 1e-12 and current_tick > 0:
        idx = bisect_right(starts, current_tick - 1) - 1
        if idx < 0:
            idx = 0

        segment_start, tempo = segments[idx]
        seg_start = max(0, segment_start)
        seg_ticks = current_tick - seg_start
        seg_seconds = (seg_ticks * tempo) / (1_000_000.0 * ticks_per_beat)

        if idx > 0 and seg_seconds < remaining:
            remaining -= seg_seconds
            current_tick = seg_start
            continue

        needed_ticks = seconds_to_ticks(remaining, tempo, ticks_per_beat)
        return max(0, current_tick - needed_ticks)

    return max(0, current_tick)


def normalize_gap_mode(mode):
    aliases = {
        'delay': 'delay_next',
        'd': 'delay_next',
        'delay_next': 'delay_next',
        'shorten': 'shorten_previous',
        's': 'shorten_previous',
        'shorten_previous': 'shorten_previous',
        'both': 'both',
        'b': 'both',
    }
    normalized = aliases.get(mode)
    if normalized is None:
        raise ValueError(f"Invalid gap mode: {mode}")
    return normalized


def process_track_absolute_pedal_gap(
    track,
    track_index,
    ticks_per_beat,
    tempo_segments,
    tempo_starts,
    gap_seconds,
    gap_mode,
    debug=False,
):
    if gap_mode not in ('delay_next', 'shorten_previous', 'both'):
        raise ValueError(f"Unsupported gap mode: {gap_mode}")

    events = []
    abs_tick = 0
    for order, msg in enumerate(track):
        abs_tick += msg.time
        events.append({
            'abs': abs_tick,
            'order': order,
            'msg': msg.copy(time=0),
        })

    eot_events = [ev for ev in events if ev['msg'].type == 'end_of_track']
    max_track_tick = eot_events[-1]['abs'] if eot_events else None

    # Group CC 64 (sustain pedal) events per MIDI channel so multiple channels
    # in the same track don't interfere with each other.
    cc64_by_channel = {}
    for ev in events:
        msg = ev['msg']
        if msg.type == 'control_change' and msg.control == 64:
            cc64_by_channel.setdefault(msg.channel, []).append(ev)

    total_adjustments = 0
    total_gap_ticks = 0

    for channel, cc_events in cc64_by_channel.items():
        last_val = 0
        last_pedal_up_event = None
        last_pedal_down_tick = None

        for i, ev in enumerate(cc_events):
            msg = ev['msg']
            if msg.value < 64:
                last_pedal_up_event = ev

            if msg.value >= 64 and last_val < 64 and last_pedal_up_event is not None:
                up_tick = last_pedal_up_event['abs']
                down_tick = ev['abs']
                elapsed_seconds = seconds_between_ticks(
                    up_tick,
                    down_tick,
                    ticks_per_beat,
                    tempo_segments,
                    tempo_starts,
                )

                if elapsed_seconds < gap_seconds:
                    missing_seconds = gap_seconds - elapsed_seconds

                    # Lower bound for moving pedal-up earlier: don't cross the
                    # previous pedal-down on this channel (or tick 0).
                    min_up_tick = 0 if last_pedal_down_tick is None else last_pedal_down_tick

                    # Upper bound for delaying pedal-down: don't cross the next
                    # CC 64 event on this channel or the track's end_of_track.
                    max_down_tick = cc_events[i + 1]['abs'] if i + 1 < len(cc_events) else None
                    if max_track_tick is not None:
                        max_down_tick = (
                            max_track_tick
                            if max_down_tick is None
                            else min(max_down_tick, max_track_tick)
                        )

                    new_up_tick = up_tick
                    new_down_tick = down_tick

                    if gap_mode == 'shorten_previous':
                        target_up = tick_before_seconds(
                            up_tick,
                            missing_seconds,
                            ticks_per_beat,
                            tempo_segments,
                            tempo_starts,
                        )
                        new_up_tick = max(min_up_tick, target_up)
                    elif gap_mode == 'delay_next':
                        target_down = tick_after_seconds(
                            down_tick,
                            missing_seconds,
                            ticks_per_beat,
                            tempo_segments,
                            tempo_starts,
                        )
                        new_down_tick = (
                            target_down
                            if max_down_tick is None
                            else min(max_down_tick, target_down)
                        )
                    else:  # 'both' (centered)
                        half_seconds = missing_seconds / 2.0
                        target_up = tick_before_seconds(
                            up_tick,
                            half_seconds,
                            ticks_per_beat,
                            tempo_segments,
                            tempo_starts,
                        )
                        new_up_tick = max(min_up_tick, target_up)

                        remaining_seconds = max(
                            0.0,
                            gap_seconds
                            - seconds_between_ticks(
                                new_up_tick,
                                down_tick,
                                ticks_per_beat,
                                tempo_segments,
                                tempo_starts,
                            ),
                        )
                        target_down = tick_after_seconds(
                            down_tick,
                            remaining_seconds,
                            ticks_per_beat,
                            tempo_segments,
                            tempo_starts,
                        )
                        new_down_tick = (
                            target_down
                            if max_down_tick is None
                            else min(max_down_tick, target_down)
                        )

                        # If delaying was capped, shift pedal-up earlier further
                        # if room remains so the requested gap is still reached.
                        still_missing = max(
                            0.0,
                            gap_seconds
                            - seconds_between_ticks(
                                new_up_tick,
                                new_down_tick,
                                ticks_per_beat,
                                tempo_segments,
                                tempo_starts,
                            ),
                        )
                        if still_missing > 1e-12 and new_up_tick > min_up_tick:
                            extra_target_up = tick_before_seconds(
                                new_up_tick,
                                still_missing,
                                ticks_per_beat,
                                tempo_segments,
                                tempo_starts,
                            )
                            new_up_tick = max(min_up_tick, extra_target_up)

                    actual_shortened = up_tick - new_up_tick
                    actual_delayed = new_down_tick - down_tick

                    if actual_shortened > 0:
                        last_pedal_up_event['abs'] = new_up_tick
                    if actual_delayed > 0:
                        ev['abs'] = new_down_tick

                    if actual_shortened > 0 or actual_delayed > 0:
                        total_adjustments += 1
                        total_gap_ticks += (actual_shortened + actual_delayed)

                    if debug:
                        final_gap = seconds_between_ticks(
                            new_up_tick,
                            new_down_tick,
                            ticks_per_beat,
                            tempo_segments,
                            tempo_starts,
                        )
                        print(
                            f"[debug] track={track_index} ch={channel} tick={down_tick} "
                            f"elapsed={elapsed_seconds:.6f}s "
                            f"shortened={actual_shortened} delayed={actual_delayed} "
                            f"final_gap={final_gap:.6f}s"
                        )

            if msg.value >= 64:
                last_pedal_down_tick = ev['abs']

            last_val = msg.value

    # Re-sort events by absolute tick, keeping end_of_track after any other event
    # at the same tick and preserving original relative order otherwise.
    events.sort(key=lambda item: (item['abs'], item['msg'].type == 'end_of_track', item['order']))

    new_track = mido.MidiTrack()
    prev_abs = 0
    for ev in events:
        delta = ev['abs'] - prev_abs
        prev_abs = ev['abs']
        new_track.append(ev['msg'].copy(time=delta))

    return new_track, total_adjustments, total_gap_ticks


def is_initial_setup_event(msg):
    if msg.type == 'end_of_track':
        return False
    if msg.is_meta:
        return True
    if msg.type in ('program_change', 'sysex'):
        return True
    if msg.type == 'control_change' and msg.control != 64:
        return True
    return False


def add_track_buffers(tracks, ticks_per_beat, start_buffer_beats=0.0, end_buffer_beats=0.0):
    if start_buffer_beats < 0 or end_buffer_beats < 0:
        raise ValueError("Buffer lengths must be non-negative.")

    start_ticks = int(round(start_buffer_beats * ticks_per_beat))
    end_ticks = int(round(end_buffer_beats * ticks_per_beat))

    if start_ticks == 0 and end_ticks == 0:
        return tracks, 0, 0

    parsed_tracks = []
    global_end_tick = 0

    for track in tracks:
        events = []
        eot_msg = None
        abs_tick = 0
        track_end_tick = 0

        for order, msg in enumerate(track):
            abs_tick += msg.time
            if msg.type == 'end_of_track':
                eot_msg = msg.copy(time=0)
                if abs_tick > track_end_tick:
                    track_end_tick = abs_tick
                continue

            new_abs = abs_tick
            if start_ticks > 0 and not (abs_tick == 0 and is_initial_setup_event(msg)):
                new_abs += start_ticks

            if new_abs > track_end_tick:
                track_end_tick = new_abs

            events.append({
                'abs': new_abs,
                'order': order,
                'msg': msg.copy(time=0),
            })

        # Keep track end aligned with the shifted timeline even if the track
        # only had setup events / end_of_track at tick 0.
        shifted_orig_end = abs_tick + start_ticks if abs_tick > 0 else track_end_tick
        track_end_tick = max(track_end_tick, shifted_orig_end)
        if track_end_tick > global_end_tick:
            global_end_tick = track_end_tick

        parsed_tracks.append((events, eot_msg))

    target_end_tick = global_end_tick + end_ticks
    buffered_tracks = []

    for events, eot_msg in parsed_tracks:
        events.sort(key=lambda item: (item['abs'], item['order']))
        new_track = mido.MidiTrack()
        prev_abs = 0

        for ev in events:
            delta = ev['abs'] - prev_abs
            prev_abs = ev['abs']
            new_track.append(ev['msg'].copy(time=delta))

        eot = eot_msg if eot_msg is not None else mido.MetaMessage('end_of_track', time=0)
        new_track.append(eot.copy(time=max(0, target_end_tick - prev_abs)))
        buffered_tracks.append(new_track)

    return buffered_tracks, start_ticks, end_ticks


def process_pedal(
    input_file,
    output_file,
    gap_seconds=0.15,
    gap_mode='delay_next',
    start_buffer_beats=2.0,
    end_buffer_beats=4.0,
    debug=False,
):
    if not os.path.exists(input_file):
        print(f"Error: Input file '{input_file}' not found.")
        return

    mid = mido.MidiFile(input_file)
    new_mid = mido.MidiFile(type=mid.type, ticks_per_beat=mid.ticks_per_beat)
    tempo_segments, tempo_starts = build_tempo_map(mid)

    print(f"--- Processing: {input_file} ---")

    total_adjustments = 0
    total_gap_ticks = 0
    processed_tracks = []

    for track_index, track in enumerate(mid.tracks):
        new_track, track_adjustments, track_gap_ticks = process_track_absolute_pedal_gap(
            track,
            track_index,
            mid.ticks_per_beat,
            tempo_segments,
            tempo_starts,
            gap_seconds,
            gap_mode,
            debug=debug,
        )
        processed_tracks.append(new_track)
        total_adjustments += track_adjustments
        total_gap_ticks += track_gap_ticks

    processed_tracks, start_ticks, end_ticks = add_track_buffers(
        processed_tracks,
        mid.ticks_per_beat,
        start_buffer_beats=start_buffer_beats,
        end_buffer_beats=end_buffer_beats,
    )
    for track in processed_tracks:
        new_mid.tracks.append(track)

    new_mid.save(output_file)
    print(
        f"--- Summary: adjusted {total_adjustments} pedal transitions, "
        f"enforced {total_gap_ticks} total gap ticks ---"
    )
    if start_ticks > 0 or end_ticks > 0:
        print(
            f"--- Buffers: added {start_buffer_beats:g} beats ({start_ticks} ticks) at start, "
            f"{end_buffer_beats:g} beats ({end_ticks} ticks) at end ---"
        )
    print(f"--- Success! Notes are preserved. Saved to {output_file} ---")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Fix consecutive sustain pedal transitions by enforcing a minimum gap."
    )
    parser.add_argument("input", help="Input MIDI file path")
    parser.add_argument(
        "-g",
        "--gap-seconds",
        type=float,
        default=0.15,
        help="Minimum pedal-up to pedal-down gap in seconds (default: 0.15)",
    )
    parser.add_argument(
        "-m",
        "--gap-mode",
        default="delay",
        help=(
            "How to create the gap between pedal transitions (default: delay). "
            "Short names: delay, shorten, both. "
            "Also accepted: delay_next, shorten_previous, d, s, b."
        ),
    )
    parser.add_argument(
        "--start-beats",
        type=float,
        default=2.0,
        help="Silent buffer to add at the start in beats (default: 2.0, 0 to disable)",
    )
    parser.add_argument(
        "--end-beats",
        type=float,
        default=4.0,
        help="Silent buffer to add at the end in beats (default: 4.0, 0 to disable)",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Print per-adjustment debug details",
    )

    args = parser.parse_args()

    try:
        gap_mode = normalize_gap_mode(args.gap_mode)
    except ValueError as exc:
        parser.error(str(exc))

    if args.start_beats < 0 or args.end_beats < 0:
        parser.error("--start-beats and --end-beats must be non-negative.")

    base, ext = os.path.splitext(args.input)
    output_file = f"{base}_pedalfix{ext or '.mid'}"
    # If file already exists, append a number to avoid overwriting
    if os.path.exists(output_file):
        base, ext = os.path.splitext(output_file)
        i = 1
        while os.path.exists(f"{base}_{i}{ext}"):
            i += 1
        output_file = f"{base}_{i}{ext}"

    process_pedal(
        args.input,
        output_file,
        gap_seconds=args.gap_seconds,
        gap_mode=gap_mode,
        start_buffer_beats=args.start_beats,
        end_buffer_beats=args.end_beats,
        debug=args.debug,
    )
