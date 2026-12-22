"""Load and validate script.json into small dataclasses.

The loader is deliberately forgiving about shape so you can paste in your own
script.json: times may be seconds (8.5), "8s" or "m:ss.xx"; lyrics may be timed
objects or plain strings (spread evenly over the scene); characters may be a
dict or a list.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ScriptError(ValueError):
    """script.json is missing something or has inconsistent timings."""


@dataclass
class LyricLine:
    start: float
    end: float
    text: str
    # Optional sung time of every whitespace-separated word (song seconds),
    # e.g. from align_lyrics.py. Without it, words are spread over the line.
    word_starts: list[float] | None = None


@dataclass
class Character:
    key: str
    name: str
    description: str
    ref: str | None = None  # optional explicit reference-image path


@dataclass
class Scene:
    id: str
    start: float
    end: float
    visual: str
    lyrics: list[LyricLine]
    characters: list[str]  # character keys that appear in this clip

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class Script:
    title: str
    style: str
    characters: dict[str, Character]
    scenes: list[Scene]
    captions: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    path: Path | None = None

    @property
    def duration(self) -> float:
        return max(s.end for s in self.scenes)

    def scene_ids(self) -> list[str]:
        return [s.id for s in self.scenes]

    def lyric_lines(self) -> list[LyricLine]:
        return sorted((line for s in self.scenes for line in s.lyrics), key=lambda l: l.start)


_CLOCK_RE = re.compile(r"^(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


def parse_time(value: Any) -> float:
    """Seconds from 8, 8.5, "8.5", "8s", "0:08.5" or "1:02:03.5"."""
    if isinstance(value, bool):
        raise ScriptError(f"Can't read time value {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text.endswith("s"):
            text = text[:-1].strip()
        try:
            return float(text)
        except ValueError:
            pass
        m = _CLOCK_RE.match(text)
        if m:
            hours = int(m.group(1) or 0)
            return hours * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    raise ScriptError(f"Can't read time value {value!r} (use seconds like 8.5 or 'm:ss.xx')")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _flatten_style(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(_flatten_style(v) for v in value if v)
    if isinstance(value, dict):
        return " ".join(f"{k.replace('_', ' ').capitalize()}: {_flatten_style(v)}." for k, v in value.items() if v)
    return str(value)


def _first(d: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _parse_characters(raw: Any) -> dict[str, Character]:
    items: list[tuple[str, dict]] = []
    if isinstance(raw, dict):
        for key, val in raw.items():
            items.append((key, {"description": val} if isinstance(val, str) else dict(val)))
    elif isinstance(raw, list):
        for val in raw:
            if not isinstance(val, dict):
                raise ScriptError("Each entry in 'characters' must be an object with a name and description")
            key = _first(val, "id", "key", "name")
            if not key:
                raise ScriptError("A character is missing an 'id' or 'name'")
            items.append((str(key), val))
    elif raw is not None:
        raise ScriptError("'characters' must be an object or a list")

    chars: dict[str, Character] = {}
    for key, val in items:
        k = slug(key)
        desc = _first(val, "description", "desc", "look")
        if not desc:
            raise ScriptError(f"Character {key!r} has no description")
        chars[k] = Character(k, str(_first(val, "name", default=key)), _flatten_style(desc), val.get("ref"))
    return chars


def _even_lyrics(texts: list[str], start: float, end: float) -> list[LyricLine]:
    slot = (end - start) / len(texts)
    gap = min(0.2, slot * 0.1)
    return [LyricLine(start + i * slot, start + (i + 1) * slot - gap, t) for i, t in enumerate(texts)]


def _parse_word_starts(item: dict, line: LyricLine, scene_id: str, warnings: list[str]) -> list[float] | None:
    raw = item.get("word_starts")
    if raw is None:
        return None
    try:
        starts = [parse_time(x) for x in raw]
    except (ScriptError, TypeError):
        warnings.append(f"Scene {scene_id}: unreadable word_starts for {line.text!r}; ignoring them")
        return None
    n_words = len(line.text.split())
    if len(starts) != n_words:
        warnings.append(f"Scene {scene_id}: {line.text!r} has {n_words} words but {len(starts)} word_starts; ignoring them")
        return None
    if any(b < a for a, b in zip(starts, starts[1:])) or starts[0] < line.start - 0.5 or starts[-1] > line.end + 0.5:
        warnings.append(f"Scene {scene_id}: word_starts for {line.text!r} are out of order or outside the line; ignoring them")
        return None
    return starts


def _parse_lyrics(raw: Any, start: float, end: float, scene_id: str, warnings: list[str] | None = None) -> list[LyricLine]:
    warnings = [] if warnings is None else warnings
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        raw = [line for line in raw.splitlines() if line.strip()]
    if not isinstance(raw, list):
        raise ScriptError(f"Scene {scene_id}: 'lyrics' must be a list or a string")

    timed: list[LyricLine] = []
    untimed: list[str] = []
    for item in raw:
        if isinstance(item, str):
            untimed.append(item.strip())
            continue
        if not isinstance(item, dict):
            raise ScriptError(f"Scene {scene_id}: lyric entries must be strings or objects")
        text = str(_first(item, "text", "line", "lyric", default="")).strip()
        if not text:
            continue
        if "start" in item and "end" in item:
            line = LyricLine(parse_time(item["start"]), parse_time(item["end"]), text)
            line.word_starts = _parse_word_starts(item, line, scene_id, warnings)
            timed.append(line)
        else:
            untimed.append(text)
    if timed and untimed:
        raise ScriptError(f"Scene {scene_id}: give every lyric line a start/end, or none of them")
    lines = timed or _even_lyrics(untimed, start, end)
    for line in lines:
        if line.end <= line.start:
            raise ScriptError(f"Scene {scene_id}: lyric {line.text!r} ends before it starts")
    return lines


def _scene_characters(scene_raw: dict, visual: str, chars: dict[str, Character], scene_id: str) -> list[str]:
    explicit = scene_raw.get("characters")
    if explicit is None:
        # Default: characters whose name is mentioned in the visual prompt.
        return [k for k, c in chars.items() if re.search(rf"\b{re.escape(c.name)}\b", visual, re.IGNORECASE)]
    keys = []
    for ref in explicit:
        k = slug(str(ref))
        match = chars.get(k) or next((c for c in chars.values() if slug(c.name) == k), None)
        if match is None:
            raise ScriptError(f"Scene {scene_id}: unknown character {ref!r} (known: {', '.join(chars)})")
        keys.append(match.key)
    return keys


def parse_script(data: dict, path: Path | None = None) -> Script:
    if not isinstance(data, dict):
        raise ScriptError("script.json must contain a JSON object")
    chars = _parse_characters(data.get("characters"))
    style = _flatten_style(_first(data, "style_line", "style", "style_bible"))
    raw_scenes = _first(data, "scenes", "clips")
    if not raw_scenes:
        raise ScriptError("script.json has no 'scenes'")

    scenes: list[Scene] = []
    warnings: list[str] = []
    prev_end = 0.0
    for i, s in enumerate(raw_scenes):
        sid = str(_first(s, "id", "clip", "name", default=chr(ord("A") + i))).strip()
        start = parse_time(s["start"]) if "start" in s else prev_end
        if "end" in s:
            end = parse_time(s["end"])
        elif "duration" in s:
            end = start + parse_time(s["duration"])
        else:
            raise ScriptError(f"Scene {sid}: needs 'end' or 'duration'")
        if end <= start:
            raise ScriptError(f"Scene {sid}: end ({end}) must be after start ({start})")
        visual = str(_first(s, "visual", "prompt", "visual_prompt", default="")).strip()
        if not visual:
            raise ScriptError(f"Scene {sid}: missing 'visual' prompt")
        if abs(start - prev_end) > 0.05:
            warnings.append(f"Scene {sid} starts at {start:.2f}s but the previous scene ends at {prev_end:.2f}s")
        lyrics = _parse_lyrics(_first(s, "lyrics", "lyric"), start, end, sid, warnings)
        for line in lyrics:
            if line.start < start - 0.5 or line.end > end + 0.5:
                warnings.append(f"Scene {sid}: lyric {line.text!r} ({line.start:.2f}-{line.end:.2f}s) is outside the scene")
        scenes.append(Scene(sid, start, end, visual, lyrics, _scene_characters(s, visual, chars, sid)))
        prev_end = end

    ids = [s.id for s in scenes]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise ScriptError(f"Duplicate scene ids: {', '.join(dupes)}")

    return Script(
        title=str(_first(data, "title", "episode", default="Untitled")),
        style=style,
        characters=chars,
        scenes=scenes,
        captions=dict(data.get("captions") or {}),
        warnings=warnings,
        path=path,
    )


CHANNEL_FILE = "channel.json"
# Settings an episode inherits from channel.json (the episode's own values win).
CHANNEL_KEYS = ("style_line", "style", "style_bible", "characters", "captions", "youtube", "tiktok", "reels", "suno")
_DICT_MERGE = ("characters", "captions", "youtube", "tiktok", "reels", "suno")


def read_json(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ScriptError(f"File not found: {path}") from None
    except json.JSONDecodeError as e:
        raise ScriptError(f"{path} is not valid JSON: {e}") from None


def find_channel(script_path: Path) -> Path | None:
    """channel.json next to the script or one/two folders up; otherwise the one next to this code."""
    here = Path(script_path).resolve().parent
    for folder in (here, here.parent, here.parent.parent):
        candidate = folder / CHANNEL_FILE
        if candidate.exists():
            return candidate
    fallback = Path(__file__).resolve().parent / CHANNEL_FILE
    return fallback if fallback.exists() else None


def _absolute_refs(characters: Any, base: Path) -> Any:
    def fix(c):
        if isinstance(c, dict) and c.get("ref") and not Path(c["ref"]).is_absolute():
            return {**c, "ref": str((base / c["ref"]).resolve())}
        return c

    if isinstance(characters, dict):
        return {k: fix(v) for k, v in characters.items()}
    if isinstance(characters, list):
        return [fix(v) for v in characters]
    return characters


def merge_channel(episode: dict, channel: dict, channel_dir: Path) -> dict:
    merged = {k: v for k, v in channel.items() if k in CHANNEL_KEYS}
    if "characters" in merged:
        merged["characters"] = _absolute_refs(merged["characters"], channel_dir)
    for key, value in episode.items():
        if key in _DICT_MERGE and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def load_script_data(path: Path) -> dict:
    """The episode's JSON with channel.json defaults filled in."""
    data = read_json(path)
    channel = find_channel(path)
    if channel and channel.resolve() != Path(path).resolve():
        data = merge_channel(data, read_json(channel), channel.parent)
    return data


def load_script(path: Path) -> Script:
    return parse_script(load_script_data(path), Path(path))
