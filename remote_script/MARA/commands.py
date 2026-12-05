"""Commands of the MARA protocol, independent of Live's ControlSurface.

`Commands` works on any object that looks like Live's `Song` (the real one
inside Live, a fake one in the tests). Every command takes a dict and returns
a JSON-serialisable result or raises `CommandError`.

Parameters are addressed as (track, device, param):
  track   "t<n>" (normal track), "r<n>" (return track) or "m" (master)
  device  device index on that track, or "mixer" (volume, pan, send A…)
  param   parameter name (exact, case-insensitive) or index

Values can be set raw (`value`, Live's internal range) or as `target` in the
units Live displays (dB, Hz, %): the script then searches the raw value whose
display matches, so the app never needs to know each device's internal scale.
"""
import math
import re


class CommandError(Exception):
    pass


_NUMBER = re.compile(r"(-?inf|-?\d+(?:\.\d+)?)\s*(k)?", re.IGNORECASE)


def parse_display(text):
    """«-3.0 dB» → -3.0, «1.20 kHz» → 1200, «-inf dB» → -inf, «50L» → -50, «C» → 0."""
    text = str(text).strip()
    if text.upper() == "C":
        return 0.0
    pan = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([LR])", text, re.IGNORECASE)
    if pan:
        return float(pan.group(1)) * (-1 if pan.group(2).upper() == "L" else 1)
    m = _NUMBER.search(text)
    if not m:
        return None
    if m.group(1).lower().endswith("inf"):
        return -math.inf if m.group(1).startswith("-") else math.inf
    return float(m.group(1)) * (1000.0 if m.group(2) else 1.0)


def _display(param, value=None):
    try:
        return param.str_for_value(param.value if value is None else value)
    except Exception:
        return str(param.value if value is None else value)


TAP = "MARA Tap"
DUCKER = "MARA Duck"


def _number(text):
    """A display as a number in its smallest unit: Live shows long times in seconds («1.00 s»), short ones in
    milliseconds («2.00 ms»); without this, 1 s reads as less than 2 ms."""
    value = parse_display(text)
    if value is None:
        return None
    t = str(text).strip().lower()
    if t.endswith(" s") or (t.endswith("s") and not t.endswith("ms") and t[:-1].strip().replace(".", "").replace("-", "").isdigit()):
        return value * 1000.0
    return value


def _routing_name(route):
    return str(route.get("display_name", "")) if isinstance(route, dict) else str(getattr(route, "display_name", ""))


def _routing_options(device, prop):
    value = getattr(device, prop)
    return list(value.get(prop, [])) if isinstance(value, dict) else list(value)


def _stem(name):
    """Browser item name without a device file extension, lower case: «MARA Tap.amxd» → «mara tap»."""
    name = name.lower()
    for ext in (".amxd", ".adv", ".adg", ".vst3", ".component", ".vst"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def _param_info(index, p):
    return {
        "index": index,
        "name": p.name,
        "value": p.value,
        "min": p.min,
        "max": p.max,
        "display": _display(p),
        "quantized": bool(getattr(p, "is_quantized", False)),
        "automated": int(getattr(p, "automation_state", 0)) != 0,  # 1 playing, 2 overridden by a manual change
        "items": [str(v) for v in getattr(p, "value_items", [])] if getattr(p, "is_quantized", False) else [],
    }


class Commands:
    def __init__(self, song, browser=None, log=None):
        self.song = song
        self.browser = browser
        self.log = log or (lambda *_: None)

    # ── addressing ──────────────────────────────────────────────────────────
    def _tracks(self):
        out = [("t%d" % i, "track", t) for i, t in enumerate(self.song.tracks)]
        out += [("r%d" % i, "return", t) for i, t in enumerate(self.song.return_tracks)]
        out.append(("m", "master", self.song.master_track))
        return out

    def _track(self, key):
        for k, _, t in self._tracks():
            if k == key:
                return t
        raise CommandError("unknown track %r" % key)

    def _mixer_params(self, track):
        mixer = track.mixer_device
        params = [("Volume", mixer.volume)]
        if hasattr(mixer, "panning"):
            params.append(("Pan", mixer.panning))
        for i, s in enumerate(getattr(mixer, "sends", []) or []):
            params.append(("Send %s" % chr(65 + i), s))
        return params

    def _param(self, track, device, param):
        if device == "mixer":
            params = self._mixer_params(track)
            if isinstance(param, int):
                return params[param][1]
            for name, p in params:
                if name.lower() == str(param).lower():
                    return p
            raise CommandError("unknown mixer parameter %r" % param)
        devices = list(track.devices)
        if not isinstance(device, int) or not 0 <= device < len(devices):
            raise CommandError("unknown device %r" % device)
        params = list(devices[device].parameters)
        if isinstance(param, int):
            if not 0 <= param < len(params):
                raise CommandError("unknown parameter %r" % param)
            return params[param]
        for p in params:
            if p.name.lower() == str(param).lower():
                return p
        raise CommandError("device %r has no parameter %r" % (devices[device].name, param))

    # ── commands ────────────────────────────────────────────────────────────
    def ping(self, _):
        return {"pong": True}

    def role_context(self, _):
        """Read instrument identities inside racks once per run, without copying parameters.

        Pad.note is the rack's actual mapping; MIDI note 36 is not assumed to be a
        kick. Only populated pads are returned, with mute/solo and nested devices.
        See https://docs.cycling74.com/apiref/lom/rackdevice/ and /drumpad/.
        """
        def device_info(d, depth, budget):
            if depth > 6 or budget[0] <= 0:
                return None
            budget[0] -= 1
            params = list(getattr(d, "parameters", []))
            out = {"name": d.name, "class_name": getattr(d, "class_name", ""),
                   "type": int(getattr(d, "type", 0)),
                   "enabled": next((p.value >= 0.5 for p in params if p.name == "Device On"), True)}
            try:
                sample = getattr(d, "sample", None)
                path = getattr(sample, "file_path", "") if sample is not None else ""
                if path:
                    out["sample_name"] = str(path).replace("\\", "/").rsplit("/", 1)[-1]
            except Exception:
                pass  # not every instrument exposes a sample

            def chain_info(c):
                children = [device_info(child, depth + 1, budget) for child in c.devices]
                return {"name": c.name, "muted": bool(getattr(c, "mute", False)),
                        "solo": bool(getattr(c, "solo", False)), "devices": [x for x in children if x]}

            pads = list(getattr(d, "drum_pads", [])) if getattr(d, "can_have_drum_pads", False) else []
            if pads:
                out["drum_pads"] = [{"name": p.name, "note": int(p.note), "muted": bool(p.mute),
                                     "solo": bool(p.solo), "chains": [chain_info(c) for c in p.chains]}
                                    for p in pads if len(p.chains)]
            elif getattr(d, "can_have_chains", False):
                out["chains"] = [chain_info(c) for c in d.chains]
            return out

        tracks = {}
        for key, kind, track in self._tracks():
            if kind == "master":
                continue
            budget = [512]
            devices = [device_info(d, 0, budget) for d in track.devices]
            counts = None
            if getattr(track, "has_midi_input", False):
                try:
                    counts = {}
                    clips = list(getattr(track, "arrangement_clips", []))
                    clips += [slot.clip for slot in getattr(track, "clip_slots", []) if slot.has_clip
                              and getattr(slot.clip, "is_playing", False)]
                    for clip in clips:
                        if not clip.is_midi_clip or getattr(clip, "muted", False):
                            continue
                        for note in clip.get_notes_extended(0, 128, clip.start_marker, clip.end_marker - clip.start_marker):
                            if not getattr(note, "mute", False) and note.velocity > 0:
                                pitch = str(int(note.pitch))
                                counts[pitch] = counts.get(pitch, 0) + 1
                except Exception:
                    counts = None  # unavailable is different from a part with no notes
            tracks[key] = {"devices": [d for d in devices if d], "played_notes": counts}
        return {"tracks": tracks}

    def _arrangement(self):
        """Where the song's arrangement has unmuted clips, and how many session clips exist.

        MARA plays the arrangement; clips that only sit in Session View stay silent there.
        None when this Live exposes no arrangement clips (unknown, not empty).
        """
        spans, session, known = [], 0, False
        for _, kind, track in self._tracks():
            if kind != "track" or re.search(r"(^|[^a-z])ref(erence)?([^a-z]|$)", track.name.strip().lower()):
                continue
            try:
                if hasattr(track, "arrangement_clips"):
                    known = True
                    spans += [(float(c.start_time), float(c.end_time)) for c in track.arrangement_clips
                              if not getattr(c, "muted", False) and c.end_time > c.start_time]
                session += sum(1 for s in getattr(track, "clip_slots", []) if getattr(s, "has_clip", False))
            except Exception:
                continue
        if not known:
            return None
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        # Lit «Back to Arrangement»: a launched or stopped session clip overrides the arrangement on some track.
        return {"spans": merged, "session_clips": session,
                "back_to_arranger": bool(getattr(self.song, "back_to_arranger", False))}

    def get_set(self, _):
        tracks = []
        for key, kind, t in self._tracks():
            group = None
            if kind == "track" and getattr(t, "is_grouped", False):
                group = getattr(t.group_track, "name", None)
            tracks.append({
                "key": key,
                "kind": kind,
                "name": t.name,
                "is_group": bool(getattr(t, "is_foldable", False)),
                "group": group,
                "muted": bool(getattr(t, "mute", False)) if kind != "master" else False,
                "output": getattr(getattr(t, "output_routing_type", None), "display_name", None),
                "output_channel": _routing_name(getattr(t, "output_routing_channel", None)),
                "mixer": [dict(_param_info(i, p), name=n) for i, (n, p) in enumerate(self._mixer_params(t))],
                "devices": [
                    {
                        "index": i,
                        "name": d.name,
                        "class_name": getattr(d, "class_name", d.name),
                        "type": int(getattr(d, "type", 0)),  # 1 instrument, 2 audio effect, 4 MIDI effect
                        "params": [_param_info(j, p) for j, p in enumerate(d.parameters)],
                    }
                    for i, d in enumerate(t.devices)
                ],
            })
        return {
            "capabilities": {"sidechain_ducking": True, "aligned_capture": True},
            "name": getattr(self.song, "name", "") or "",
            "file_path": getattr(self.song, "file_path", "") or "",
            "tempo": self.song.tempo,
            "is_playing": self.song.is_playing,
            "metronome": bool(getattr(self.song, "metronome", False)),
            "cue_volume": getattr(getattr(self.song.master_track.mixer_device, "cue_volume", None), "value", None),
            "song_time": self.song.current_song_time,
            "loop": {"on": self.song.loop, "start": self.song.loop_start, "length": self.song.loop_length},
            "cue_points": sorted(
                [{"name": c.name, "time": c.time} for c in getattr(self.song, "cue_points", [])],
                key=lambda c: c["time"],
            ),
            "arrangement": self._arrangement(),
            "tracks": tracks,
        }

    def format_values(self, req):
        """Format saved raw values without changing the live parameter."""
        p = self._param(self._track(req["track"]), req["device"], req["param"])
        return {"displays": [_display(p, float(value)) for value in req.get("values", [])[:64]]}

    def set(self, req):
        p = self._param(self._track(req["track"]), req["device"], req["param"])
        if "target" in req:
            value = self._search(p, float(req["target"]))
        else:
            value = float(req["value"])
        value = max(p.min, min(p.max, value))
        if getattr(p, "is_quantized", False):
            value = round(value)
        p.value = value
        return {"value": p.value, "display": _display(p)}

    def batch(self, req):
        results, errors = [], []
        for change in req.get("changes", []):
            try:
                results.append(self.set(change))
            except Exception as e:  # one bad change must not stop the others
                errors.append({"change": change, "error": str(e)})
                results.append(None)
        return {"results": results, "errors": errors}

    def get(self, req):
        p = self._param(self._track(req["track"]), req["device"], req["param"])
        return {"value": p.value, "display": _display(p), "min": p.min, "max": p.max}

    def load_device(self, req):
        """Load a device into a track's chain: at the end, but before the last «MARA Tap» so it keeps measuring
        last (Main can have a second tap in front of its loudness chain).

        `source` is «audio_effects» (built-in devices such as «EQ Eight», the
        default), «user_library» (e.g. the «MARA Tap» device itself) or
        «plugins» (installed VST3/AU plugins such as «Pro-L 2»).
        """
        if self.browser is None:
            raise CommandError("browser not available")
        source = req.get("source", "audio_effects")
        if source not in ("audio_effects", "user_library", "plugins"):
            raise CommandError("unknown source %r" % source)
        track = self._track(req["track"])
        item = self._find_item(getattr(self.browser, source), req["name"].lower(), 6)
        if item is None:
            raise CommandError("device %r not found in the browser" % req["name"])
        devices = list(track.devices)
        taps = [i for i, d in enumerate(devices) if d.name == TAP]
        at = taps[-1] if taps and _stem(req["name"]) != TAP.lower() else len(devices)
        self.song.view.selected_track = track
        self.browser.load_item(item)  # Live appends at the end of the chain of the selected track
        if at < len(devices):
            new = list(track.devices)[-1]
            self.song.move_device(new, track, at)
        # The selection is given back once at the end of a run («view»), never right after a load: switching the
        # selected track at once could send the device to another track.
        return {"index": at}

    def _give_back_view(self, track):
        """Loading selects the track and appoints the device (the blue hand): give both back to the user."""
        try:
            if track is not None:
                self.song.view.selected_track = track
        except Exception:
            pass
        try:
            self.song.appointed_device = None
        except Exception:
            pass

    def view(self, req):
        """The user's selected track; with `selected_track` it is selected again, and no device stays appointed."""
        if "selected_track" in req:
            track = None
            if req["selected_track"]:
                try:
                    track = self._track(req["selected_track"])
                except Exception:
                    track = None
            self._give_back_view(track)
        selected = self.song.view.selected_track
        key = next((k for k, _, t in self._tracks() if t == selected), None)
        return {"selected_track": key}

    def create_ducker(self, req):
        """Create one bounded parallel sidechain Compressor, or leave the set unchanged.

        Routing follows CompressorDevice's input_routing_type/channel API:
        https://docs.cycling74.com/apiref/lom/compressordevice/
        Only a newly created device is configured. Existing compressors are never
        repurposed, and failures remove the new device before returning an error.
        """
        key, source_key = req["track"], req["source_track"]
        if key == source_key or not key.startswith("t") or not source_key.startswith("t"):
            raise CommandError("ducking requires two different normal tracks")
        track, source = self._track(key), self._track(source_key)
        if any(getattr(t, "is_foldable", False) or getattr(t, "mute", False) or getattr(t, "is_frozen", False)
               for t in (track, source)):
            raise CommandError("cannot duck a group, muted or frozen track")
        source_matches = [t for _, _, t in self._tracks() if t.name == source.name]
        if len(source_matches) != 1:
            raise CommandError("sidechain source name is ambiguous")
        for d in track.devices:
            if d.name.startswith(DUCKER):
                raise CommandError("a MARA ducker already exists; do not stack ducking")
            if getattr(d, "class_name", "") in ("Compressor2", "GlueCompressor"):
                params = {p.name: p.value for p in d.parameters}
                if params.get("Device On", 1) < 0.5 or params.get("S/C On", 0) >= 0.5:
                    raise CommandError("existing disabled or sidechain compressor is left alone")
        level = float(req["source_level_dbfs"])
        depth = float(req.get("reduction_db", 2.0))
        release = float(req.get("release_ms", 120.0))
        if not all(math.isfinite(v) for v in (level, depth, release)) or not -70 <= level <= 6:
            raise CommandError("invalid measured source level or ducking settings")
        depth, release = max(0.5, min(3.0, depth)), max(50.0, min(250.0, release))
        before = list(track.devices)
        device = None
        try:
            at = self.load_device({"track": key, "name": "Compressor"})["index"]
            device = list(track.devices)[at]
            if getattr(device, "class_name", "") != "Compressor2":
                raise CommandError("Live did not load its native Compressor")
            params = {p.name: p for p in device.parameters}
            raw = {"Device On": 0, "S/C On": 1, "S/C Listen": 0, "S/C EQ On": 0,
                   "Makeup": 0, "Auto Release On/Off": 0}
            targets = {"Threshold": max(-60.0, min(0.0, level - 12.0)), "Ratio": 4.0,
                       "Attack": 2.0, "Release": release, "Output": 0.0, "S/C Gain": 0.0,
                       "S/C Mix": 100.0, "Dry/Wet": (1 - 10 ** (-depth / 20)) * 100}
            if any(name not in params for name in (*raw, *targets, "Model")):
                raise CommandError("Compressor is missing required sidechain controls")
            params["Device On"].value = 0
            routes = [r for r in _routing_options(device, "available_input_routing_types")
                      if _routing_name(r) == source.name]
            if len(routes) != 1:
                raise CommandError("sidechain source is unavailable or ambiguous")
            device.input_routing_type = routes[0]
            channels = [r for r in _routing_options(device, "available_input_routing_channels")
                        if _routing_name(r).lower() == "post fx"]
            if len(channels) != 1:
                raise CommandError("Post FX sidechain input is unavailable")
            device.input_routing_channel = channels[0]
            model = params["Model"]
            items = list(getattr(model, "value_items", []))
            if "RMS" not in items:
                raise CommandError("Compressor RMS detector is unavailable")
            model.value = model.min + items.index("RMS")
            for name, value in raw.items():
                params[name].value = value
            for name, target in targets.items():
                p = params[name]
                value = self._search(p, target)
                p.value = max(p.min, min(p.max, value))
                actual = _number(_display(p))
                if actual is None or abs(actual - target) > max(0.1, abs(target) * 0.03):
                    raise CommandError("could not set Compressor %s" % name)
            # Dry signal bounds the attenuation even if the trigger exceeds its measured level.
            # Round down the wet control if display rounding would exceed that bound.
            wet = params["Dry/Wet"]
            while parse_display(_display(wet)) > targets["Dry/Wet"] + 0.01:
                wet.value = max(wet.min, wet.value - (wet.max - wet.min) / 1000)
            device.name = "%s ← %s" % (DUCKER, source.name)
            params["Device On"].value = 1
            return {"index": at, "name": device.name}
        except Exception:
            # Identity matters: never delete an existing device after a failed browser load.
            for i in reversed(range(len(track.devices))):
                d = track.devices[i]
                if d not in before:
                    track.delete_device(i)
            raise

    def browser_tree(self, req):
        """Diagnostics: a part of Live's browser with the flags of each item."""
        root = getattr(self.browser, req.get("source", "plugins"), None)

        def node(item, depth):
            out = {"name": item.name, "loadable": bool(getattr(item, "is_loadable", False)),
                   "device": bool(getattr(item, "is_device", False)), "folder": bool(getattr(item, "is_folder", False))}
            kids = list(getattr(item, "children", []))
            if kids and depth > 0:
                out["children"] = [node(c, depth - 1) for c in kids[: req.get("limit", 20)]]
            elif kids:
                out["n_children"] = len(kids)
            return out

        return node(root, int(req.get("depth", 2))) if root is not None else None

    def list_plugins(self, _):
        """Names of the installed plugins in Live's browser, without duplicates (VST3 before AU before VST)."""
        root = getattr(self.browser, "plugins", None)
        names, seen = [], set()

        def walk(item, depth):
            for child in getattr(item, "children", []):
                if getattr(child, "is_loadable", False) and not getattr(child, "is_folder", False):
                    key = _stem(child.name)
                    if key not in seen:
                        seen.add(key)
                        names.append(child.name)
                elif depth > 0:
                    walk(child, depth - 1)

        if root is not None:
            order = {"vst3": 0, "audio units": 1, "au": 1, "vst": 2}
            for fmt in sorted(getattr(root, "children", []), key=lambda c: order.get(c.name.lower(), 3)):
                walk(fmt, 4)
        return {"plugins": names}

    def move_device(self, req):
        """Move the device at index `device` of a track to index `to` in the same chain."""
        track = self._track(req["track"])
        devices = list(track.devices)
        if not isinstance(req["device"], int) or not 0 <= req["device"] < len(devices):
            raise CommandError("unknown device %r" % req["device"])
        self.song.move_device(devices[req["device"]], track, int(req["to"]))
        return {"devices": [d.name for d in track.devices]}

    # ── reference tracks inside the project ─────────────────────────────────
    def reference_clips(self, req):
        """Audio files of the clips on tracks named «ref»/«reference» (arrangement and session), muted or not."""
        import re

        out = []
        for key, kind, track in self._tracks():
            if kind != "track" or not re.search(r"(^|[^a-z])ref(erence)?([^a-z]|$)", track.name.strip().lower()):
                continue
            clips = list(getattr(track, "arrangement_clips", []))
            clips += [slot.clip for slot in getattr(track, "clip_slots", []) if getattr(slot, "has_clip", False)]
            for clip in clips:
                path = getattr(clip, "file_path", None) if getattr(clip, "is_audio_clip", False) else None
                if path and path not in [o["file"] for o in out]:
                    out.append({"track": track.name, "key": key, "file": path})
        return {"clips": out}

    # ── harmony: MIDI notes of the arrangement ──────────────────────────────
    def midi_notes(self, req):
        """Unmuted notes of the arrangement MIDI clips of every track in [start, end) beats; drum racks left out."""
        start, end = float(req.get("start", 0.0)), float(req.get("end", 1e9))
        out = []
        for key, kind, track in self._tracks():
            if kind != "track" or getattr(track, "is_foldable", False) or not getattr(track, "has_midi_input", False):
                continue
            if any(getattr(d, "can_have_drum_pads", False) for d in track.devices):
                continue
            for clip in getattr(track, "arrangement_clips", []):
                if not clip.is_midi_clip or clip.end_time <= start or clip.start_time >= end:
                    continue
                for n in clip.get_notes_extended(0, 128, clip.start_marker, clip.end_marker - clip.start_marker):
                    if getattr(n, "mute", False):
                        continue
                    t = clip.start_time + (n.start_time - clip.start_marker)
                    if start <= t < end and t < clip.end_time:
                        out.append([key, n.pitch, round(t, 4), round(n.duration, 4), n.velocity])
        return {"notes": out}

    # ── MIDI clips: read and rewrite the notes of one track ─────────────────
    def _note_clips(self, req):
        """The MIDI clips a note command works on, with the song beat of clip time 0 for each.

        Arrangement (default): every MIDI clip of the track overlapping [start, end). Session: the clip in
        `slot`, where times are clip beats (offset 0).
        """
        track = self._track(req["track"])
        slot = req.get("slot")
        if slot is not None:
            slots = list(getattr(track, "clip_slots", []))
            slot = int(slot)
            if not 0 <= slot < len(slots) or not slots[slot].has_clip or not slots[slot].clip.is_midi_clip:
                raise CommandError("no MIDI clip in slot %d of %s" % (slot, track.name))
            return track, [(slots[slot].clip, 0.0)]
        if getattr(track, "has_midi_input", True) is False:
            raise CommandError("%s is not a MIDI track" % track.name)
        start, end = float(req.get("start", 0.0)), float(req.get("end", 1e9))
        clips = [(c, float(c.start_time) - float(c.start_marker)) for c in getattr(track, "arrangement_clips", [])
                 if c.is_midi_clip and c.end_time > start and c.start_time < end]
        return track, sorted(clips, key=lambda x: float(x[0].start_time))

    def clip_notes(self, req):
        """Notes of a track's MIDI clips as [pitch, start, duration, velocity, mute]: arrangement clips in song
        beats within [start, end), or the session clip in `slot` in clip beats."""
        track, clips = self._note_clips(req)
        session = req.get("slot") is not None
        start, end = float(req.get("start", 0.0)), float(req.get("end", 1e9))
        out = []
        for clip, off in clips:
            lo, hi = float(clip.start_marker), float(clip.end_marker)
            notes = []
            for n in clip.get_notes_extended(0, 128, lo, hi - lo):
                t = float(n.start_time) + off
                if session or (start <= t < end and t < float(clip.end_time)):
                    notes.append([int(n.pitch), round(t, 4), round(float(n.duration), 4), int(round(n.velocity)),
                                  bool(getattr(n, "mute", False))])
            notes.sort(key=lambda x: (x[1], x[0]))
            info = {"name": getattr(clip, "name", ""), "looping": bool(getattr(clip, "looping", False)),
                    "notes": notes}
            if session:
                info["length"] = round(float(getattr(clip, "length", hi - lo)), 4)
            else:
                info.update(start=round(float(clip.start_time), 4), end=round(float(clip.end_time), 4))
            out.append(info)
        return {"track": track.name, "clips": out}

    def set_clip_notes(self, req):
        """Replace the notes that start in [start, end) by `notes` = [[pitch, start, duration, velocity], …].

        Arrangement: song beats, each note goes into the clip it starts in; notes outside every clip are
        returned, not created. Session (`slot`): clip beats of that clip. keep=true adds without removing.
        One undo step in Live.
        """
        track, clips = self._note_clips(req)
        if not clips:
            raise CommandError("no MIDI clip on %s between beat %s and %s" % (track.name, req.get("start"), req.get("end")))
        session = req.get("slot") is not None
        start, end = float(req["start"]), float(req["end"])
        notes = [list(n) for n in req.get("notes") or []]
        placed, added, removed = set(), 0, 0
        begin, finish = getattr(self.song, "begin_undo_step", None), getattr(self.song, "end_undo_step", None)
        if begin:
            begin()
        try:
            for clip, off in clips:
                if session:
                    s_lo, s_hi = start, end
                else:
                    s_lo, s_hi = max(start, float(clip.start_time)), min(end, float(clip.end_time))
                    if s_hi <= s_lo:
                        continue
                c_lo, c_hi = s_lo - off, s_hi - off
                if not req.get("keep"):
                    removed += len(list(clip.get_notes_extended(0, 128, c_lo, c_hi - c_lo)))
                    _remove_notes(clip, c_lo, c_hi - c_lo)
                batch = []
                for i, n in enumerate(notes):
                    if i in placed or not s_lo <= float(n[1]) < s_hi:
                        continue
                    placed.add(i)
                    pitch = max(0, min(127, int(n[0])))
                    duration = max(1.0 / 128, float(n[2]))
                    velocity = max(1.0, min(127.0, float(n[3]) if len(n) > 3 and n[3] is not None else 100.0))
                    batch.append((pitch, float(n[1]) - off, duration, velocity))
                if batch:
                    _add_notes(clip, batch)
                    added += len(batch)
        finally:
            if finish:
                finish()
        return {"track": track.name, "removed": removed, "added": added,
                "outside_clips": [notes[i] for i in range(len(notes)) if i not in placed]}

    # ── capturing the master (for listening with CLAP) ──────────────────────
    def preview_output(self, req):
        """Temporarily disconnect hardware output without muting the recorded signal."""
        master = self.song.master_track
        if req.get("muted") is True:
            if not hasattr(self, "_preview_output"):
                route = next((r for r in getattr(master, "available_output_routing_types", [])
                              if _routing_name(r) == "Sends Only"), None)
                if route is None:
                    raise CommandError("silent preview recording is not available on this output")
                # Live routing objects become invalid after changing the type or
                # reconnecting an audio device. Keep names and resolve fresh objects.
                original = {"type": _routing_name(master.output_routing_type),
                            "channel": _routing_name(master.output_routing_channel)}
                master.output_routing_type = route
                self._preview_output = original
        elif req.get("muted") is False:
            original = req.get("restore") or getattr(self, "_preview_output", None)
            if original:
                self._preview_output = original
                route = next((r for r in master.available_output_routing_types
                              if _routing_name(r) == original["type"]), None)
                if route is None:
                    raise CommandError("original output %s is unavailable; reconnect the audio device" % original["type"])
                try:
                    master.output_routing_type = route
                    if original["channel"]:
                        channel = next((r for r in master.available_output_routing_channels
                                        if _routing_name(r) == original["channel"]), None)
                        if channel is None:
                            raise CommandError("original output channel %s is unavailable" % original["channel"])
                        master.output_routing_channel = channel
                except Exception:
                    # A partially restored route must not unexpectedly become audible.
                    silent = next((r for r in master.available_output_routing_types
                                   if _routing_name(r) == "Sends Only"), None)
                    if silent is not None:
                        master.output_routing_type = silent
                    raise
                del self._preview_output
        return {"muted": hasattr(self, "_preview_output"),
                "restore": getattr(self, "_preview_output", None),
                "type": _routing_name(master.output_routing_type),
                "channel": _routing_name(master.output_routing_channel)}

    def capture_start(self, req):
        """New audio track recording the master («Resampling») or, with `source`, one track after its devices,
        into its first clip slot; monitoring off."""
        song = self.song
        self._silence_click()
        source = self._track(req["source"]) if req.get("source") else None
        song.create_audio_track(-1)
        track = list(song.tracks)[-1]
        track.name = "MARA Capture"
        inputs = list(getattr(track, "available_input_routing_types", []))
        want = source.name.lower() if source is not None else "resampling"
        routing = next((r for r in inputs if r.display_name.lower() == want), None)
        if routing is None:
            song.delete_track(len(list(song.tracks)) - 1)
            raise CommandError("no input «%s» on the new track" % want)
        track.input_routing_type = routing
        if source is not None:
            channels = list(getattr(track, "available_input_routing_channels", []))
            post = next((c for c in channels if "post fx" in c.display_name.lower()), None)
            if post is not None:
                track.input_routing_channel = post
        track.current_monitoring_state = 2  # Off: hearing the master on it again would feed back
        track.arm = True
        slot = list(track.clip_slots)[0]
        try:
            if "start" in req:
                # Position and launch in the same Live command, after track creation.
                # Do not depend on the user's global launch quantization or TCP latency.
                song.is_playing = False
                song.current_song_time = float(req["start"])
                slot.fire(record_length=float(req.get("beats", 64)), launch_quantization=0)
                song.is_playing = True
            else:
                slot.fire(record_length=float(req.get("beats", 64)))
        except Exception:
            song.delete_track(len(list(song.tracks)) - 1)
            raise
        return {"track": len(list(song.tracks)) - 1}

    def capture_status(self, req):
        track = list(self.song.tracks)[int(req["track"])]
        slot = list(track.clip_slots)[0]
        clip = slot.clip if slot.has_clip else None
        return {"recording": bool(getattr(slot, "is_recording", False)),
                "file": getattr(clip, "file_path", None) if clip is not None else None}

    def capture_cleanup(self, req):
        """Delete the capture track; the recorded file stays in the project's Samples/Recorded folder.

        Never deletes a track that is still recording (that can crash Live): it stops the recording first and
        answers {"pending": true}; the caller asks again a moment later."""
        tracks = list(self.song.tracks)
        index = int(req["track"])
        if 0 <= index < len(tracks) and tracks[index].name in {"MixMatch Capture", "MARA Capture"}:
            track = tracks[index]
            slot = list(track.clip_slots)[0]
            if getattr(slot, "is_recording", False) or getattr(slot, "is_triggered", False):
                track.arm = False
                slot.stop()
                return {"pending": True}
            track.arm = False
            self.song.delete_track(index)
        self.song.back_to_arranger = False  # the session clip had taken over this track only; play the arrangement
        return {"tracks": len(list(self.song.tracks))}

    def rename_device(self, req):
        """Give a device MARA created a name that says what it is («MARA Trim»)."""
        track = self._track(req["track"])
        index = req["device"]
        if not isinstance(index, int) or not 0 <= index < len(list(track.devices)):
            raise CommandError("unknown device %r" % index)
        name = str(req["name"])[:60]
        if not name.startswith("MARA "):
            raise CommandError("only MARA devices are renamed")
        list(track.devices)[index].name = name
        return {"name": name}

    def delete_device(self, req):
        """Remove the device at `device` (index) from a track's chain."""
        track = self._track(req["track"])
        index = req["device"]
        if not isinstance(index, int) or not 0 <= index < len(list(track.devices)):
            raise CommandError("unknown device %r" % index)
        track.delete_device(index)
        return {"devices": len(list(track.devices))}

    def re_enable_automation(self, _):
        """Let automation play again after a parameter was changed by hand (Live's «Re-Enable Automation»)."""
        self.song.re_enable_automation()
        return {"ok": True}

    def _silence_click(self):
        # Cue bypasses Main: count-in and browser/clip previews may remain audible
        # even with the metronome off. MARA monitors the mix through Main only.
        self.song.metronome = False
        cue = getattr(self.song.master_track.mixer_device, "cue_volume", None)
        if cue is not None:
            if not hasattr(self, "_cue_before") and cue.value > cue.min:
                self._cue_before = cue.value   # given back by «restore_cue» at the end of a run
            cue.value = cue.min

    def restore_cue(self, _):
        """The cue level the user had before MARA silenced it."""
        cue = getattr(self.song.master_track.mixer_device, "cue_volume", None)
        if cue is not None and hasattr(self, "_cue_before"):
            cue.value = self._cue_before
            del self._cue_before
        return {"cue_volume": None if cue is None else cue.value}

    def transport(self, req):
        # Disable the click before MARA starts playback, including resumed runs.
        # Read-only transport polling must not change Live's settings.
        if req.get("play") is True or req.get("metronome") is False:
            self._silence_click()
        # Live refuses a loop that reaches past the end of the song, also for a moment in between:
        # shorten first, then move the start, then set the final length.
        if "loop_length" in req:
            self.song.loop_length = min(self.song.loop_length, float(req["loop_length"]))
        if "loop_start" in req:
            self.song.loop_start = float(req["loop_start"])
        if "loop_length" in req:
            self.song.loop_length = float(req["loop_length"])
        if "loop" in req:
            self.song.loop = bool(req["loop"])
        # Live resumes where it last stopped, whatever current_song_time says while stopped,
        # and start_playing() begins at the start marker. So: start first, then jump.
        if req.get("play") is True and not self.song.is_playing:
            self.song.continue_playing()
        elif req.get("play") is False:
            self.song.stop_playing()
        if "time" in req:
            self.song.current_song_time = float(req["time"])
        return {"is_playing": self.song.is_playing, "song_time": self.song.current_song_time}

    # ── helpers ─────────────────────────────────────────────────────────────
    def _search(self, p, target):
        """Raw value whose display is closest to `target`, assuming the display rises with the value."""
        lo, hi = p.min, p.max
        f_lo, f_hi = _number(_display(p, lo)), _number(_display(p, hi))
        if f_lo is None or f_hi is None:
            raise CommandError("cannot read the display of %r" % p.name)
        if target <= f_lo:
            return lo
        if target >= f_hi:
            return hi
        for _ in range(48):
            mid = (lo + hi) / 2.0
            f = _number(_display(p, mid))
            if f is None:
                break
            if f < target:
                lo = mid
            else:
                hi = mid
        return hi  # the smallest value whose display reaches the target, so «-1.5 dB» shows as -1.5

    def _find_item(self, parent, name, depth):
        for child in getattr(parent, "children", []):
            if _stem(child.name) == name and getattr(child, "is_loadable", True):
                return child
        if depth > 0:
            for child in getattr(parent, "children", []):
                found = self._find_item(child, name, depth - 1)
                if found is not None:
                    return found
        return None

    def run(self, req):
        cmd = req.get("cmd")
        fn = getattr(self, cmd, None) if isinstance(cmd, str) and not cmd.startswith("_") and cmd != "run" else None
        if fn is None:
            raise CommandError("unknown command %r" % cmd)
        return fn(req)


class _Note(object):
    """Stand-in for Live.Clip.MidiNoteSpecification outside Live (tests)."""

    def __init__(self, pitch, start_time, duration, velocity=100.0, mute=False):
        self.pitch, self.start_time, self.duration, self.velocity, self.mute = pitch, start_time, duration, velocity, mute


def _add_notes(clip, notes):
    """Add (pitch, time, duration, velocity) in clip beats: Live 11+ add_new_notes, Live 10 set_notes."""
    if hasattr(clip, "add_new_notes"):
        try:
            import Live
            spec = Live.Clip.MidiNoteSpecification
        except Exception:
            spec = _Note
        clip.add_new_notes(tuple(spec(pitch=p, start_time=t, duration=d, velocity=v, mute=False)
                                 for p, t, d, v in notes))
    else:
        clip.set_notes(tuple((p, t, d, v, False) for p, t, d, v in notes))


def _remove_notes(clip, from_time, time_span):
    """Remove every note that starts in [from_time, from_time + time_span) (clip beats)."""
    if hasattr(clip, "remove_notes_extended"):
        clip.remove_notes_extended(0, 128, from_time, time_span)
    else:
        clip.remove_notes(from_time, 0, time_span, 128)
