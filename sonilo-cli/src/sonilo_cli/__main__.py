from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, NoReturn, Optional, Tuple
from urllib.parse import urlparse

from sonilo import Sonilo
from sonilo.errors import APIError, SoniloError
from sonilo.resources.tasks import DEFAULT_WAIT_TIMEOUT

from sonilo_cli import __version__, credentials
from sonilo_cli.login import LoginError, cmd_login, cmd_logout, cmd_whoami


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that fails with `sonilo: <msg>` and exit code 1."""

    def error(self, message: str) -> NoReturn:  # noqa: D401
        sys.stderr.write(f"sonilo: {message}\n")
        raise SystemExit(1)


def _fail(message: str) -> NoReturn:
    sys.stderr.write(f"sonilo: {message}\n")
    raise SystemExit(1)


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2))


def _wrote(path: Any, size: int) -> None:
    print(f"Wrote {path} ({size:,} bytes)")


# --- --segments ----------------------------------------------------------
#
# `segments` is the only structured parameter the API takes — every other
# flag on this CLI is a scalar. The value follows the curl / gh / aws
# convention for anything that can get long: a leading `@` makes the value a
# *source* to read from rather than the value itself, and `@-` means stdin.
#
# Validation here is deliberately shape-only. The server owns the semantic
# rules (first segment at 0, minimum spacing, the label enum, item caps) and
# a copy of them in the CLI would drift the moment the backend changes, so a
# request that is the right shape but the wrong content is left to earn its
# own 422.

_STDIN = "@-"


class _SegmentShape(NamedTuple):
    """One command's segment contract, as used for validation and messages."""

    summary: str
    """What a correct segment looks like, shown verbatim in errors."""
    required: Tuple[Tuple[str, str], ...]
    optional: Tuple[Tuple[str, str], ...]
    foreign: Tuple[str, ...]
    """Fields that belong to the *other* shape — see _check_segment."""


MUSIC_SHAPE = _SegmentShape(
    summary="{start, prompt, label?}",
    required=(("start", "number"), ("prompt", "string")),
    optional=(("label", "string"),),
    foreign=("end",),
)

SFX_SHAPE = _SegmentShape(
    summary="{start, end, prompt}",
    required=(("start", "number"), ("end", "number"), ("prompt", "string")),
    optional=(),
    foreign=("label",),
)

# JSON booleans are not numbers, but bool is an int subclass in Python, so
# `isinstance(True, int)` would let `{"start": true}` through.
_TYPE_CHECKS = {
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
}


def _describe(value: Any) -> str:
    """Name a JSON value the way the error messages talk about it. For an
    object this lists its keys, which is what makes a shape mix-up obvious."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an empty array" if not value else "an array"
    if isinstance(value, dict):
        return f"an object with keys {', '.join(value)}" if value else "an object with no keys"
    return "an unsupported value"


def _read_segments_source(raw: str) -> Tuple[str, str]:
    """Resolve a raw --segments value to (text, source name for errors)."""
    if not raw.startswith("@"):
        return raw, "--segments"
    if raw == _STDIN:
        return sys.stdin.read(), "stdin"
    path = raw[1:]
    if not path:
        _fail("--segments @ needs a filename, e.g. --segments @segments.json (@- reads stdin)")
    try:
        return Path(path).read_text(), path
    except OSError as exc:
        _fail(f"could not read segments from {path}: {exc.strerror or exc}")


def _check_segment(item: Any, index: int, shape: _SegmentShape, command: str) -> None:
    expected = f"{command} segments take {shape.summary}"
    # Element-level problems name the offending index (0-based, matching the
    # Node CLI): an array is usually three or four items, and pointing at one
    # saves the reader counting. The shape mismatch below is the exception —
    # it is a whole-payload mistake, so it reads better without an index.
    if not isinstance(item, dict):
        _fail(f"{expected} — element {index} is not an object")
    # A key that belongs to the *other* shape is the tell for the one
    # predictable mistake here — SFX-shaped segments on a music command, or
    # the reverse — so it is reported instead of forwarded, even though it
    # would otherwise look like a required field is merely missing. Keys that
    # belong to neither shape pass through untouched, so a field added to the
    # API later needs no CLI release.
    if any(key in item for key in shape.foreign) or any(
        field not in item for field, _ in shape.required
    ):
        _fail(f"{expected} — got {_describe(item)}")
    for field, kind in shape.required + shape.optional:
        if field in item and not _TYPE_CHECKS[kind](item[field]):
            _fail(f'{expected} — "{field}" must be a {kind} (element {index})')


def parse_segments(
    raw: Optional[str], shape: _SegmentShape, command: str
) -> Optional[List[Dict[str, Any]]]:
    """Read, parse and shape-check one --segments value.

    `raw` is the flag as typed (inline JSON, `@file`, or `@-`). Returns None
    when the flag was not given, so the field stays out of the request
    entirely rather than being sent as an empty list.
    """
    if raw is None:
        return None
    text, source = _read_segments_source(raw)
    try:
        value = json.loads(text)
    except ValueError as exc:
        _fail(f"could not parse segments from {source}: {exc}")
    if not isinstance(value, list) or not value:
        _fail(
            f"{command} --segments must be a non-empty JSON array of "
            f"{shape.summary} objects — got {_describe(value)}"
        )
    for index, item in enumerate(value):
        _check_segment(item, index, shape, command)
    return value


def _ducking(args: argparse.Namespace) -> Optional[bool]:
    """Resolve --ducking / --no-ducking, or None to let the server default win.

    `ducking` used to be default-ON server-side, so the only direction worth
    expressing was turning it off and --no-ducking was the only flag. It is now
    default-OFF, which makes --ducking the useful one. --no-ducking is kept
    because dropping it would turn every script that passes it into a hard
    argparse error; it now sends the explicit False the server would have
    applied anyway.

    Passing both is a contradiction with no sensible winner, so it exits rather
    than silently picking one.
    """
    on = getattr(args, "ducking", False)
    off = getattr(args, "no_ducking", False)
    if on and off:
        raise SystemExit("pass at most one of --ducking or --no-ducking")
    if on:
        return True
    if off:
        return False
    return None


def _segments(args: argparse.Namespace) -> Optional[List[Dict[str, Any]]]:
    """parse_segments() for whichever subcommand is running."""
    return parse_segments(args.segments, args.segments_shape, args.command)


def _expired(iso: str) -> bool:
    """Whether a stored credential's expiry has passed.

    Reuses login's parser so both paths agree on what "expired" means, and on
    treating an unparseable timestamp as *not* expired — the API is the
    authority on whether a key works, and refusing to run over a formatting
    quirk would be worse than letting a dead key earn its own 401.
    """
    from sonilo_cli.login import _is_expired

    return _is_expired(iso)


def build_client(api_key: Optional[str], path: Optional[Path] = None) -> Sonilo:
    api_base = os.environ.get("SONILO_API_URL", credentials.DEFAULT_API_BASE).rstrip("/")
    # Order is a compatibility promise: an exported SONILO_API_KEY keeps winning
    # over a stored credential, so upgrading never moves someone's account.
    key = api_key or os.environ.get("SONILO_API_KEY")
    if not key:
        stored = credentials.read_credential(api_base, path)
        if stored is not None:
            if _expired(stored.get("expires_at", "")):
                _fail('your sonilo login expired — run "sonilo login" again')
            key = stored["api_key"]
    if not key:
        _fail(
            'no API key — run "sonilo login", or pass --api-key <key>, or set '
            "the SONILO_API_KEY environment variable"
        )
    # Identify as the CLI rather than inheriting the SDK's own name, so CLI
    # traffic stays separable from direct SDK use in server-side analytics.
    return Sonilo(api_key=key, client_name="cli-python", client_version=__version__)


def format_trial_summary(trial: Optional[Dict[str, Any]]) -> Optional[str]:
    """One-line human summary of the free calls an account was granted, e.g.
    "Free trial: text-to-music 1/2 left, video-to-music 0/1 left".

    Services with no free calls are left out: accounts get a free credit
    instead, so `granted` is normally 0, and "0/0 left" would read as "you
    cannot use this" when the call is simply paid from the balance. Returns
    None when that leaves nothing to report.
    """
    if not trial:
        return None
    parts = [
        # Service keys are task_types (text_to_music); show them the way the
        # endpoints and the error messages spell them (text-to-music).
        f"{service.replace('_', '-')} {quota['remaining']}/{quota['granted']} left"
        for service, quota in trial.items()
        if quota["granted"] > 0
    ]
    return f"Free trial: {', '.join(parts)}" if parts else None


def cmd_account(client: Sonilo, args: argparse.Namespace) -> None:
    services = client.account.services()
    _print_json(services)
    # stdout stays pure JSON so `sonilo account | jq` keeps working; the
    # human-readable summary goes to stderr.
    summary = format_trial_summary(services.get("trial"))
    if summary is not None:
        sys.stderr.write(f"{summary}\n")


def cmd_usage(client: Sonilo, args: argparse.Namespace) -> None:
    _print_json(client.account.usage(days=args.days))


def _music_output(args: argparse.Namespace, fmt: str) -> str:
    return args.output if args.output is not None else f"output.{fmt}"


def _variant_path(out: str, index: int) -> str:
    """Turn one --output value into a per-variant path: `clip.mp4` + `1`
    becomes `clip.1.mp4`. Same transform as _stem_path/_language_path, used
    whenever --variants > 1 fans a single --output into one file per variant."""
    base = Path(out)
    return str(base.with_name(f"{base.stem}.{index}{base.suffix}"))


def _save_music_variants(result: Any, out: str) -> None:
    """Save every entry of an async music result's `audio` list. With
    --variants unset (or 1) this is a single file at `out`, byte-identical
    to the pre-variants behaviour; with --variants > 1 it fans out to
    `out.0.ext`, `out.1.ext`, etc."""
    count = len(result.audio or [])
    if count <= 1:
        path = result.save(out)
        _wrote(path, path.stat().st_size)
        return
    for index in range(count):
        path = result.save(_variant_path(out, index), index=index)
        _wrote(path, path.stat().st_size)


# Matched to the separation service's own ceiling on top of the generation
# wait: separation runs after generation, typically adds 2-6 minutes and gives
# up after 30 (1800s), so the SDK's generic DEFAULT_WAIT_TIMEOUT alone would
# abandon a stems task the user has already been charged the generation for —
# the same reasoning as DUBBING_WAIT_TIMEOUT below.
STEMS_WAIT_TIMEOUT = DEFAULT_WAIT_TIMEOUT + 1800.0

_MUSIC_STEMS = ("drums", "bass", "vocals", "other")


def _save_music_stems(result: Any, out: str) -> None:
    """Save the separated stems of an async music result next to `out`,
    `take.m4a` becoming `take.drums.m4a` etc. — the same transform --stem
    applies on the sound commands. With several variants the stem files pick
    up the entry's own stream_index (`take.0.drums.m4a`), matching the
    indexed file _save_music_variants wrote for that stream.

    Entries are matched by stream_index, never list position — the list can
    be shorter than `audio`. `stems_error` is a warning, not a failure, and
    never suppresses the partial stems that did come back: the music itself
    succeeded and separation is free, so incomplete stems must not turn the
    whole command into an error exit."""
    if result.stems_error:
        sys.stderr.write(f"sonilo: stem separation incomplete: {result.stems_error}\n")
    entries = result.stems or []
    if not entries:
        if not result.stems_error:
            sys.stderr.write("sonilo: task succeeded but returned no stems\n")
        return
    multi = len(result.audio or []) > 1
    for entry in entries:
        base = _variant_path(out, entry.stream_index) if multi else out
        for stem in _MUSIC_STEMS:
            media = getattr(entry, stem, None)
            if media is None:
                continue
            path = result.save_stem(
                _stem_path(base, stem, media),
                which=stem, stream_index=entry.stream_index,
            )
            _wrote(path, path.stat().st_size)


def cmd_text_to_music(client: Sonilo, args: argparse.Namespace) -> None:
    fmt = args.format
    multi = args.variants is not None and args.variants > 1
    use_async = args.use_async or fmt != "m4a" or multi or args.stems
    out = _music_output(args, fmt)
    segments = _segments(args)
    if use_async:
        result = client.text_to_music.generate_async(
            prompt=args.prompt,
            duration=args.duration,
            segments=segments,
            output_format=fmt if fmt != "m4a" else None,
            variants_num=args.variants,
            stems=True if args.stems else None,
            timeout=STEMS_WAIT_TIMEOUT if args.stems else DEFAULT_WAIT_TIMEOUT,
        )
        _save_music_variants(result, out)
        if args.stems:
            _save_music_stems(result, out)
    else:
        track = client.text_to_music.generate(
            prompt=args.prompt, duration=args.duration, segments=segments
        )
        path = track.save(out)
        _wrote(path, len(track.audio))


def cmd_video_to_music(client: Sonilo, args: argparse.Namespace) -> None:
    fmt = args.format
    multi = args.variants is not None and args.variants > 1
    use_async = (
        args.use_async or fmt != "m4a" or args.isolate_vocals or args.preserve_speech
        or multi or args.stems
    )
    out = _music_output(args, fmt)
    segments = _segments(args)
    if use_async:
        result = client.video_to_music.generate_async(
            video=args.video,
            video_url=args.video_url,
            prompt=args.prompt,
            segments=segments,
            isolate_vocals=args.isolate_vocals or None,
            preserve_speech=args.preserve_speech or None,
            output_format=fmt if fmt != "m4a" else None,
            variants_num=args.variants,
            prompt_influence=args.prompt_influence,
            stems=True if args.stems else None,
            timeout=STEMS_WAIT_TIMEOUT if args.stems else DEFAULT_WAIT_TIMEOUT,
        )
        _save_music_variants(result, out)
        if args.stems:
            _save_music_stems(result, out)
    else:
        # prompt_influence rides the streaming path too — it is a generation
        # parameter, not a finalize-time one, so it never forces async.
        track = client.video_to_music.generate(
            video=args.video, video_url=args.video_url, prompt=args.prompt,
            segments=segments, prompt_influence=args.prompt_influence,
        )
        path = track.save(out)
        _wrote(path, len(track.audio))


_SFX_FORMATS = ["wav", "mp3", "aac", "flac"]


def cmd_text_to_sfx(client: Sonilo, args: argparse.Namespace) -> None:
    out = args.output if args.output is not None else f"output.{args.format}"
    result = client.text_to_sfx.generate(
        prompt=args.prompt, duration=args.duration, audio_format=args.format
    )
    path = result.save(out)
    _wrote(path, path.stat().st_size)


def cmd_video_to_sfx(client: Sonilo, args: argparse.Namespace) -> None:
    out = args.output if args.output is not None else f"output.{args.format}"
    result = client.video_to_sfx.generate(
        video=args.video, video_url=args.video_url,
        prompt=args.prompt, segments=_segments(args), audio_format=args.format,
    )
    path = result.save(out)
    _wrote(path, path.stat().st_size)


_SOUND_STEMS = ["music", "music_processed", "sfx"]


def _stem_path(out: str, stem: str, media: Any) -> str:
    base = Path(out)
    ext = ""
    if media is not None and getattr(media, "url", None):
        ext = Path(urlparse(media.url).path).suffix
    return str(base.with_name(f"{base.stem}.{stem}{ext or base.suffix}"))


def _run_sound(client: Sonilo, args: argparse.Namespace, resource: Any, default_ext: str) -> None:
    out = args.output if args.output is not None else f"output.{default_ext}"
    # video-to-video-sound only. Its parser is the only one that defines the
    # flag, and video_to_sound.generate() does not accept the keyword at all,
    # so it has to be omitted here rather than forwarded as None — the same
    # split the SDK enforces by never passing it from the audio resource.
    extra: Dict[str, Any] = {}
    if getattr(args, "keep_original_sound", False):
        extra["keep_original_sound"] = True
    result = resource.generate(
        video=args.video,
        video_url=args.video_url,
        music_prompt=args.music_prompt,
        sfx_prompt=args.sfx_prompt,
        segments=_segments(args),
        preserve_speech=True if args.preserve_speech else None,
        ducking=_ducking(args),
        variants_num=args.variants,
        **extra,
    )
    multi = args.variants is not None and args.variants > 1 and len(result.outputs) > 1
    if not multi:
        path = result.save(out)
        _wrote(path, path.stat().st_size)
        for stem in args.stems or []:
            stem_path = _stem_path(out, stem, getattr(result, stem, None))
            saved = result.save_stem(stem_path, which=stem)
            _wrote(saved, saved.stat().st_size)
        return
    for index, entry in enumerate(result.outputs):
        variant_out = _variant_path(out, index)
        path = result.save(variant_out, index=index)
        _wrote(path, path.stat().st_size)
        for stem in args.stems or []:
            stem_path = _stem_path(variant_out, stem, getattr(entry, stem, None))
            saved = result.save_stem(stem_path, which=stem, index=index)
            _wrote(saved, saved.stat().st_size)


def cmd_video_to_sound(client: Sonilo, args: argparse.Namespace) -> None:
    _run_sound(client, args, client.video_to_sound, "wav")


def cmd_video_to_video_sound(client: Sonilo, args: argparse.Namespace) -> None:
    _run_sound(client, args, client.video_to_video_sound, "mp4")


def _run_video(args: argparse.Namespace, resource: Any, **params: Any) -> None:
    """Run one of the video-returning endpoints and save the result.

    These return the source picture with the generated audio muxed in — no
    stems — so the default destination is an `.mp4`, matching
    video-to-video-sound. A `variants_num` in `params` fans out into one
    indexed file per variant when it is greater than 1; otherwise this stays
    the single-file save from before variants existed.
    """
    out = args.output if args.output is not None else "output.mp4"
    result = resource.generate(video=args.video, video_url=args.video_url, **params)
    variants = params.get("variants_num")
    if variants is not None and variants > 1 and len(result.videos) > 1:
        for index in range(len(result.videos)):
            path = result.save(_variant_path(out, index), index=index)
            _wrote(path, path.stat().st_size)
        return
    path = result.save(out)
    _wrote(path, path.stat().st_size)


def cmd_video_to_video_music(client: Sonilo, args: argparse.Namespace) -> None:
    _run_video(
        args,
        client.video_to_video_music,
        prompt=args.prompt,
        # Unset flags forward None, not False, so the server default stands —
        # same reasoning as --ducking on the sound commands. Both ducking and
        # keep_original_sound are default-OFF server-side, so each is only ever
        # sent to change the default, never to restate it.
        keep_original_sound=True if args.keep_original_sound else None,
        ducking=_ducking(args),
        preserve_speech=True if args.preserve_speech else None,
        isolate_vocals=True if args.isolate_vocals else None,
        variants_num=args.variants,
        prompt_influence=args.prompt_influence,
    )


def cmd_video_to_video_sfx(client: Sonilo, args: argparse.Namespace) -> None:
    _run_video(
        args,
        client.video_to_video_sfx,
        prompt=args.prompt,
        segments=_segments(args),
    )


# The music-bed extensions audio-ducking accepts for a local --music file —
# the MCP server's _AUDIO_EXTS, kept identical so the two surfaces accept and
# reject the same files. A whitelist (not a video-extension blacklist) because
# the failure it guards against is silent: the API never probes the music
# input for a video stream, so a video sent there is mishandled without an
# error. The voice input needs no such guard — it may legitimately be audio
# or video, and the API probes it.
_MUSIC_AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac")


def cmd_audio_ducking(client: Sonilo, args: argparse.Namespace) -> None:
    if args.music is not None and Path(args.music).suffix.lower() not in _MUSIC_AUDIO_EXTS:
        _fail(
            f"--music must be an audio file ({', '.join(_MUSIC_AUDIO_EXTS)}) — "
            "the API does not detect a video here and would mishandle it. "
            "The voice input is the one that may be a video."
        )
    result = client.audio_ducking.generate(
        voice=args.voice,
        voice_url=args.voice_url,
        music=args.music,
        music_url=args.music_url,
    )
    # Default output name follows what actually came back: a .wav, or a .mp4
    # (ducked mix re-muxed in) when the voice input was a video. An explicit
    # --output is used verbatim, same as the video-out commands.
    out = args.output
    if out is None:
        ext = Path(urlparse(result.output_url or "").path).suffix
        if not ext:
            ext = ".mp4" if result.output_type == "video" else ".wav"
        out = f"output{ext}"
    path = result.save(out)
    _wrote(path, path.stat().st_size)


def _analysis_payload(result: Any) -> dict:
    """Flatten a VideoAnalysisResult back into the API's own envelope shape.

    Deliberately re-emits the wire format rather than dumping the dataclass:
    this output is meant to be piped into another tool (or read by an agent),
    and it should look identical to what GET /v1/tasks returned. None-valued
    accounting fields are dropped so a brief stays readable.

    `mode` is echoed when the API sent one. The sound-design half of a
    `both` brief — `sfx_segments` and `sfx_prompt` — is emitted only when
    present, so a `music` or `sfx` brief keeps the shape it always had.
    """
    payload: dict = {"task_id": result.task_id, "status": result.status}
    mode = getattr(result, "mode", None)
    if mode is not None:
        payload["mode"] = mode
    payload["segments"] = _segments_payload(result.segments)
    payload["variations"] = [{"prompt": v.prompt} for v in result.variations]
    sfx_segments = getattr(result, "sfx_segments", None) or []
    if sfx_segments or mode == "both":
        payload["sfx_segments"] = _segments_payload(sfx_segments)
    sfx_prompt = getattr(result, "sfx_prompt", None)
    if sfx_prompt is not None:
        payload["sfx_prompt"] = sfx_prompt
    for key in ("variants_num", "duration_seconds", "cost"):
        value = getattr(result, key, None)
        if value is not None:
            payload[key] = value
    return payload


def _segments_payload(segments: Any) -> list:
    return [
        {"start": s.start, "end": s.end, "label": s.label, "prompt": s.prompt}
        for s in segments
    ]


def cmd_video_analysis(client: Sonilo, args: argparse.Namespace) -> None:
    """video-analysis is the one command that produces no media file. The
    brief goes to stdout so it can be piped straight into the next tool;
    --output is the opt-in for keeping a copy on disk."""
    result = client.video_analysis.analyze(
        video=args.video, video_url=args.video_url,
        prompt=args.prompt, variants_num=args.variants, mode=args.mode,
        timeout=args.timeout,
    )
    if not result.variations:
        _fail("task succeeded but returned no creative brief")
    payload = _analysis_payload(result)
    if args.output is None:
        _print_json(payload)
        return
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")
    _wrote(path, path.stat().st_size)


# Matched to the dubbing backend's own ceiling: it polls its pipeline for up
# to 7200s (2 hours), so anything shorter abandons a job the user has already
# been charged for. The SDK's generic DEFAULT_WAIT_TIMEOUT of 2700s is far too
# short for this endpoint. --timeout overrides.
DUBBING_WAIT_TIMEOUT = 7200.0


def _language_path(out: str, language: str, default_suffix: str = ".mp4") -> str:
    """Turn one --output value into a per-language path: `clip.mp4` + `es`
    becomes `clip.es.mp4`. A dubbing task returns one video per language, so a
    single literal destination cannot express the result. This is the same
    transform _stem_path applies for --stem, so both flags read the same way.

    `default_suffix` only decides what an extension-less template gets, and
    defaults to dubbing's `.mp4`; proofread passes `.srt` so `--output clip`
    does not name its subtitles after a video container."""
    base = Path(out)
    return str(base.with_name(f"{base.stem}.{language}{base.suffix or default_suffix}"))


def _subtitles(values: Optional[List[str]]) -> Optional[Dict[str, str]]:
    """Turn repeated `--subtitle <lang>=<path-or-url>` values into the map the
    SDK takes. The `=` is split once only, so a Windows path or a URL with its
    own `=` survives. Neither the codes nor the language set are checked here —
    the server owns both rules and names what it refused."""
    if not values:
        return None
    subtitles: Dict[str, str] = {}
    for value in values:
        language, _, source = value.partition("=")
        language = language.strip()
        if not language or not source:
            _fail(
                f"--subtitle needs <language>=<path-or-url>, got {value!r} "
                "(e.g. --subtitle es=spanish.srt)"
            )
        if language in subtitles:
            _fail(f"--subtitle {language} given twice; one script per language")
        subtitles[language] = source
    return subtitles


def _export_line(language: str, report: Dict[str, Any]) -> str:
    """One status line per language. `alignment_loss` arrives as a float or as
    a string — the pipeline stores numbers as strings — so it is formatted
    through float() and simply omitted when it is neither."""
    status = report.get("status") or "unknown"
    line = f"Subtitle {language}: {status}"
    try:
        line += f" (alignment loss {float(report['alignment_loss']):.3f})"
    except (KeyError, TypeError, ValueError):
        pass
    error = report.get("error")
    if error:
        line += f" — {error}"
    return line


def cmd_dubbing(client: Sonilo, args: argparse.Namespace) -> None:
    out = args.output if args.output is not None else "output.mp4"
    languages = None
    if args.languages is not None:
        languages = [code.strip() for code in args.languages.split(",") if code.strip()]
        if not languages:
            _fail("--languages needs at least one language code, e.g. --languages es,fr")
    subtitles = _subtitles(args.subtitle)
    if args.export_srt and subtitles is None:
        _fail("--export-srt needs --subtitle <language>=<path-or-url> for each language")
    # Both files are derived from the same template, and the subtitle is
    # written second: an .srt template would have clip.es.srt overwrite the
    # video that had just been saved to clip.es.srt, reporting both writes as
    # successes. Refuse it here rather than destroy the deliverable.
    if args.export_srt and Path(out).suffix.lower() == ".srt":
        _fail(
            f"--output {out} ends in .srt, which --export-srt would overwrite with "
            "the subtitle — name the video (e.g. --output clip.mp4) and the .srt "
            "is written beside it"
        )
    result = client.dubbing.generate(
        video=args.video,
        video_url=args.video_url,
        languages=languages,
        ducking=_ducking(args),
        # Only sent when the flag is present, so the server keeps owning the
        # default (lip sync on).
        lipsync=False if args.no_lipsync else None,
        subtitles=subtitles,
        export_srt=True if args.export_srt else None,
        timeout=args.timeout,
    )
    if not result.outputs:
        _fail("task succeeded but returned no dubbed videos")
    for language in sorted(result.outputs):
        path = result.save(language, _language_path(out, language))
        _wrote(path, path.stat().st_size)
    if result.trial_preview:
        # The free preview translated only the first 15 seconds. Say so right
        # under the "Wrote …" line, so nobody mistakes the clip for the whole
        # video.
        print(
            result.trial_preview.get("message")
            or "Free preview: only the first 15 seconds of the video were translated."
        )
    if not args.export_srt:
        return
    # The .srt lands beside its video (clip.es.mp4 -> clip.es.srt). A blocked
    # export still delivers the video, so every requested language gets a
    # status line whether or not a file came back with it.
    for language in sorted(result.subtitle_export or result.subtitles):
        if language in result.subtitles:
            srt = Path(_language_path(out, language)).with_suffix(".srt")
            path = result.save_subtitle(language, srt)
            _wrote(path, path.stat().st_size)
        print(_export_line(language, result.subtitle_export.get(language, {})))


def _warning_line(language: str, issue: Any) -> str:
    """One line per non-blocking issue. The measurement that came with the
    code (`characters_per_second` on `high_text_speed`) is appended verbatim,
    because the codes are server-owned and each brings its own."""
    where = f"cue {issue.cue}" if issue.cue is not None else "script"
    line = f"Warning {language}: {issue.code} ({issue.severity}) at {where}"
    if issue.extras:
        details = ", ".join(f"{k}={v}" for k, v in sorted(issue.extras.items()))
        line += f" — {details}"
    return line


def cmd_proofread(client: Sonilo, args: argparse.Namespace) -> None:
    """Proofread writes one .srt per language, the same way dubbing writes one
    video per language and through the same --output template: the URLs on the
    result are presigned and expire, and the whole point of the endpoint is the
    files you then edit. The source language always comes back too, whether or
    not any target languages were asked for."""
    out = args.output if args.output is not None else "proofread.srt"
    languages = None
    if args.languages is not None:
        languages = [code.strip() for code in args.languages.split(",") if code.strip()]
        if not languages:
            _fail("--languages needs at least one language code, e.g. --languages es,fr")
    result = client.proofread.generate(
        video=args.video,
        video_url=args.video_url,
        languages=languages,
        source_language=args.source_language,
        timeout=args.timeout,
    )
    if not result.subtitles:
        _fail("task succeeded but returned no subtitle files")
    # Unlike dubbing's, this template routinely names a directory of its own
    # ("--output scripts/clip.srt"), so create it rather than fail on the write.
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    for language in sorted(result.subtitles):
        path = result.save(language, _language_path(out, language, ".srt"))
        _wrote(path, path.stat().st_size)
    print(f"Source language: {result.source_language or 'unknown'}")
    if result.cue_count is not None:
        print(f"Cues: {result.cue_count}")
    for language in sorted(result.warnings):
        for issue in result.warnings[language]:
            print(_warning_line(language, issue))


def _identity(body: Any) -> Any:
    return body


def cmd_tasks_get(client: Sonilo, args: argparse.Namespace) -> None:
    _print_json(client.tasks.get(args.task_id, parser=_identity))


def cmd_tasks_wait(client: Sonilo, args: argparse.Namespace) -> None:
    deadline = time.monotonic() + args.timeout
    while True:
        body = client.tasks.get(args.task_id, parser=_identity)
        status = body.get("status") if isinstance(body, dict) else None
        if status == "succeeded":
            _print_json(body)
            return
        if status == "failed":
            _print_json(body)
            raise SystemExit(1)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _fail(f"timed out after {args.timeout}s waiting for task {args.task_id}")
        time.sleep(min(args.poll_interval, max(0.0, remaining)))


def _add_global(parser: argparse.ArgumentParser) -> None:
    # default=SUPPRESS (not None) is required here: argparse subparsers parse
    # into a *fresh* namespace and then copy every key back onto the parent
    # namespace (see cpython's _SubParsersAction.__call__), so a subparser
    # default of None would clobber an --api-key already set on the parent
    # parser (e.g. `sonilo --api-key X account`). With SUPPRESS, the key is
    # only ever set when the flag is actually given, so it never overwrites
    # a value set elsewhere with a default.
    parser.add_argument(
        "--api-key",
        dest="api_key",
        default=argparse.SUPPRESS,
        help="Overrides the SONILO_API_KEY environment variable.",
    )


def _add_video_source(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--video", default=None, help="Local video file to score.")
    group.add_argument("--video-url", dest="video_url", default=None,
                       help="Remote video URL to score.")


def _add_segments(parser: argparse.ArgumentParser, shape: _SegmentShape) -> None:
    parser.add_argument(
        "--segments", default=None,
        help=f"Timed segments, as a JSON array of {shape.summary} objects. "
             "Pass the JSON inline, @FILE to read it from a file, "
             "or @- to read it from stdin.",
    )
    # Carried on the namespace so the one shared reader knows which contract
    # to check the value against, and can name it when the check fails.
    parser.set_defaults(segments_shape=shape)


def _add_prompt_influence(parser: argparse.ArgumentParser) -> None:
    # Only the two music-from-video commands take this — the API accepts it
    # nowhere else. type=float so 0 arrives as 0.0, a real value ("let the
    # video lead entirely"), distinct from the unset None that keeps the
    # field off the wire and leaves the API its own 0.5 default.
    parser.add_argument(
        "--prompt-influence", dest="prompt_influence", type=float, default=None,
        help="How strongly the generated music follows the prompt, 0-1 "
             "(API default 0.5). Lower values let the video lead; higher "
             "values follow the prompt more literally. Free of charge.",
    )


def _add_variants(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--variants", type=int, default=None,
        help="How many distinct variants to generate in one request, 1-10 "
             "(default 1). Cost scales linearly. Values above 1 force async and write "
             "one indexed file per variant (output.0.ext, output.1.ext, ...) "
             "instead of a single --output.",
    )


def _add_stems(parser: argparse.ArgumentParser) -> None:
    # Only the two music-generation commands take this — the API accepts it
    # nowhere else. Not to be confused with --stem on the sound commands,
    # which saves layers those endpoints already return; --stems *requests*
    # a separation the API would not otherwise run.
    parser.add_argument(
        "--stems", action="store_true",
        help="Also split the generated music into drums/bass/vocals/other "
             "stems, saved next to the output (output.drums.m4a, ...). Free "
             "of charge. Forces async, and separation typically adds 2-6 "
             "minutes to the wait. Streams that fail to separate are "
             "reported on stderr; the rest are still saved.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="sonilo", description="Command-line interface for the Sonilo API")
    parser.add_argument("--version", action="version", version=__version__)
    _add_global(parser)
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # login/logout/whoami run *before* a client exists — build_client exits when
    # no key is available, which is the exact situation login is for. The
    # needs_client=False flag is what main() checks to skip that.
    p_login = sub.add_parser("login", help="Sign in and store an API key for future commands")
    _add_global(p_login)
    p_login.add_argument("--force", action="store_true",
                         help="Sign in again even if already signed in, replacing the stored key.")
    p_login.add_argument("--no-browser", action="store_true", dest="no_browser",
                         help="Print the URL instead of opening a browser.")
    p_login.add_argument("--api-base", dest="api_base", default=None,
                         help="Sign in against a non-default API base URL.")
    p_login.set_defaults(func=lambda client, args: cmd_login(args), needs_client=False)

    p_logout = sub.add_parser("logout", help="Revoke the stored key and forget it locally")
    _add_global(p_logout)
    p_logout.add_argument("--local-only", action="store_true", dest="local_only",
                          help="Forget the credential without revoking the key server-side.")
    p_logout.add_argument("--api-base", dest="api_base", default=None,
                          help="Act on the credential for a non-default API base URL.")
    p_logout.set_defaults(func=lambda client, args: cmd_logout(args), needs_client=False)

    p_whoami = sub.add_parser("whoami", help="Show which account and key are currently active")
    _add_global(p_whoami)
    p_whoami.add_argument("--api-base", dest="api_base", default=None,
                          help="Inspect the credential for a non-default API base URL.")
    p_whoami.set_defaults(func=lambda client, args: cmd_whoami(args), needs_client=False)

    p_account = sub.add_parser("account", help="Show plan limits and available services")
    _add_global(p_account)
    p_account.set_defaults(func=cmd_account)

    p_usage = sub.add_parser("usage", help="Show usage summary")
    _add_global(p_usage)
    p_usage.add_argument("--days", type=int, default=None, help="Look-back window in days.")
    p_usage.set_defaults(func=cmd_usage)

    p_t2m = sub.add_parser("text-to-music", help="Generate music from a text prompt")
    _add_global(p_t2m)
    p_t2m.add_argument("--prompt", required=True, help="What the music should sound like.")
    p_t2m.add_argument(
        "--duration", type=int, default=None,
        help="Track length in seconds. Omit to let the length follow the prompt "
             "(or --segments).",
    )
    _add_segments(p_t2m, MUSIC_SHAPE)
    p_t2m.add_argument("--output", default=None, help="Where to save the audio.")
    p_t2m.add_argument("--format", choices=["m4a", "wav", "mp3"], default="m4a",
                       help="Output container. Anything but m4a forces async. mp3 is 320 kbps. Default: m4a")
    p_t2m.add_argument("--async", dest="use_async", action="store_true",
                       help="Submit and poll instead of streaming.")
    _add_variants(p_t2m)
    _add_stems(p_t2m)
    p_t2m.set_defaults(func=cmd_text_to_music)

    p_v2m = sub.add_parser("video-to-music", help="Generate music matched to a video")
    _add_global(p_v2m)
    _add_video_source(p_v2m)
    p_v2m.add_argument("--prompt", default=None, help="Optional creative direction.")
    _add_segments(p_v2m, MUSIC_SHAPE)
    p_v2m.add_argument("--output", default=None, help="Where to save the audio.")
    p_v2m.add_argument("--format", choices=["m4a", "wav", "mp3"], default="m4a",
                       help="Output container. Anything but m4a forces async. mp3 is 320 kbps.")
    p_v2m.add_argument("--preserve-speech", dest="preserve_speech", action="store_true",
                       help="Keep source speech in the mix. Forces async.")
    # The API ORs isolate_vocals into preserve_speech (video_to_music.py:
    # `isolate_vocals = bool(preserve_speech) or bool(isolate_vocals)`), so
    # the two flags are one feature under two names, not two behaviours.
    # isolate_vocals is the legacy name kept for existing callers.
    p_v2m.add_argument("--isolate-vocals", dest="isolate_vocals", action="store_true",
                       help="Legacy alias for --preserve-speech. Forces async.")
    p_v2m.add_argument("--async", dest="use_async", action="store_true",
                       help="Submit and poll instead of streaming.")
    _add_variants(p_v2m)
    _add_prompt_influence(p_v2m)
    _add_stems(p_v2m)
    p_v2m.set_defaults(func=cmd_video_to_music)

    p_t2s = sub.add_parser("text-to-sfx", help="Generate a sound effect from a text prompt")
    _add_global(p_t2s)
    p_t2s.add_argument("--prompt", required=True, help="What the sound effect should be.")
    p_t2s.add_argument(
        "--duration", type=float, default=None,
        help="Effect length in seconds, from 0.5. Omit for the default length.",
    )
    p_t2s.add_argument("--output", default=None, help="Where to save the audio.")
    p_t2s.add_argument("--format", choices=_SFX_FORMATS, default="wav",
                       help="Output format. Default: wav")
    p_t2s.set_defaults(func=cmd_text_to_sfx)

    p_v2s = sub.add_parser("video-to-sfx", help="Generate a sound effect matched to a video")
    _add_global(p_v2s)
    _add_video_source(p_v2s)
    p_v2s.add_argument("--prompt", default=None, help="Optional creative direction.")
    _add_segments(p_v2s, SFX_SHAPE)
    p_v2s.add_argument("--output", default=None, help="Where to save the audio.")
    p_v2s.add_argument("--format", choices=_SFX_FORMATS, default="wav",
                       help="Output format. Default: wav")
    p_v2s.set_defaults(func=cmd_video_to_sfx)

    p_v2sd = sub.add_parser(
        "video-to-sound", help="Generate matched music+sfx audio for a video"
    )
    _add_global(p_v2sd)
    _add_video_source(p_v2sd)
    p_v2sd.add_argument("--music-prompt", dest="music_prompt", default=None,
                        help="Optional creative direction for the music bed.")
    p_v2sd.add_argument("--sfx-prompt", dest="sfx_prompt", default=None,
                        help="Optional creative direction for the sound effects.")
    _add_segments(p_v2sd, SFX_SHAPE)
    p_v2sd.add_argument("--preserve-speech", dest="preserve_speech", action="store_true",
                        help="Keep source speech in the mix.")
    p_v2sd.add_argument("--ducking", dest="ducking", action="store_true",
                        help="Bring the source video's own speech into the mix and duck "
                             "the generated bed under it. Off by default, so by default "
                             "the result is the generated music and effects alone and "
                             "there is no music_processed stem.")
    p_v2sd.add_argument("--no-ducking", dest="no_ducking", action="store_true",
                        help="Explicit opt-out. Same as the default; kept so existing "
                             "scripts keep working.")
    p_v2sd.add_argument("--stem", dest="stems", action="append", choices=_SOUND_STEMS,
                        default=None, help="Also save an individual stem. Repeatable.")
    p_v2sd.add_argument("--output", default=None, help="Where to save the combined audio.")
    _add_variants(p_v2sd)
    p_v2sd.set_defaults(func=cmd_video_to_sound)

    p_v2vm = sub.add_parser(
        "video-to-video-music", help="Generate music muxed into the source video"
    )
    _add_global(p_v2vm)
    _add_video_source(p_v2vm)
    p_v2vm.add_argument("--prompt", default=None, help="Optional creative direction.")
    p_v2vm.add_argument("--keep-original-sound", dest="keep_original_sound",
                        action="store_true",
                        help="Keep the source video's whole original audio, with the "
                             "generated music under it. Off by default, so by default "
                             "the result's audio is the generated music alone. "
                             "Supersedes --preserve-speech.")
    p_v2vm.add_argument("--ducking", dest="ducking", action="store_true",
                        help="Duck the music under the voice instead of mixing it in at "
                             "a static level. No effect without --keep-original-sound "
                             "or --preserve-speech.")
    p_v2vm.add_argument("--no-ducking", dest="no_ducking", action="store_true",
                        help="Explicit opt-out. Same as the default; kept so existing "
                             "scripts keep working.")
    p_v2vm.add_argument("--preserve-speech", dest="preserve_speech", action="store_true",
                        help="Keep only the source's isolated speech in the mix.")
    # Same aliasing as video-to-music, and here the endpoint collapses the two
    # into a single boolean before it reaches the model (video_to_video.py:
    # `keep_speech = bool(preserve_speech) or bool(isolate_vocals)`), with no
    # vocals stem in the result — the output is one muxed video.
    p_v2vm.add_argument("--isolate-vocals", dest="isolate_vocals", action="store_true",
                        help="Legacy alias for --preserve-speech; no separate stem.")
    p_v2vm.add_argument("--output", default=None, help="Where to save the scored video.")
    _add_variants(p_v2vm)
    _add_prompt_influence(p_v2vm)
    p_v2vm.set_defaults(func=cmd_video_to_video_music)

    p_v2vfx = sub.add_parser(
        "video-to-video-sfx", help="Generate sound effects muxed into the source video"
    )
    _add_global(p_v2vfx)
    _add_video_source(p_v2vfx)
    p_v2vfx.add_argument("--prompt", default=None, help="Optional creative direction.")
    _add_segments(p_v2vfx, SFX_SHAPE)
    p_v2vfx.add_argument("--output", default=None, help="Where to save the scored video.")
    p_v2vfx.set_defaults(func=cmd_video_to_video_sfx)

    p_v2vsd = sub.add_parser(
        "video-to-video-sound", help="Generate matched music+sfx muxed into the source video"
    )
    _add_global(p_v2vsd)
    _add_video_source(p_v2vsd)
    p_v2vsd.add_argument("--music-prompt", dest="music_prompt", default=None,
                         help="Optional creative direction for the music bed.")
    p_v2vsd.add_argument("--sfx-prompt", dest="sfx_prompt", default=None,
                         help="Optional creative direction for the sound effects.")
    _add_segments(p_v2vsd, SFX_SHAPE)
    p_v2vsd.add_argument("--keep-original-sound", dest="keep_original_sound",
                         action="store_true",
                         help="Keep the source video's whole original audio, with the "
                              "generated music and effects under it. Off by default, so "
                              "by default the result's audio is the generated audio "
                              "alone and there is no music_processed stem. Supersedes "
                              "--preserve-speech. This command only.")
    p_v2vsd.add_argument("--preserve-speech", dest="preserve_speech", action="store_true",
                         help="Keep only the source's isolated speech in the mix.")
    p_v2vsd.add_argument("--ducking", dest="ducking", action="store_true",
                         help="Duck the generated bed under the voice instead of mixing "
                              "it in at a static level. No effect without "
                              "--keep-original-sound or --preserve-speech.")
    p_v2vsd.add_argument("--no-ducking", dest="no_ducking", action="store_true",
                         help="Explicit opt-out. Same as the default; kept so existing "
                              "scripts keep working.")
    p_v2vsd.add_argument("--stem", dest="stems", action="append", choices=_SOUND_STEMS,
                         default=None, help="Also save an individual stem. Repeatable.")
    p_v2vsd.add_argument("--output", default=None, help="Where to save the combined video.")
    _add_variants(p_v2vsd)
    p_v2vsd.set_defaults(func=cmd_video_to_video_sound)

    p_duck = sub.add_parser(
        "audio-ducking", help="Duck an existing music bed under a voice track"
    )
    _add_global(p_duck)
    voice_group = p_duck.add_mutually_exclusive_group(required=True)
    voice_group.add_argument(
        "--voice", default=None,
        help="Local voice track. May be audio or video: a video's own audio "
             "track becomes the voice, and the ducked mix is muxed back into "
             "a new video.",
    )
    voice_group.add_argument(
        "--voice-url", dest="voice_url", default=None,
        help="Remote voice audio/video URL.",
    )
    music_group = p_duck.add_mutually_exclusive_group(required=True)
    music_group.add_argument(
        "--music", default=None,
        help="Local music bed. Audio only (wav, mp3, m4a, aac, ogg, flac) — "
             "the API does not detect a video here, so the CLI rejects one.",
    )
    music_group.add_argument(
        "--music-url", dest="music_url", default=None,
        help="Remote music audio URL.",
    )
    p_duck.add_argument(
        "--output", default=None,
        help="Where to save the result. Default: output.wav, or output.mp4 "
             "when the voice input was a video.",
    )
    p_duck.set_defaults(func=cmd_audio_ducking)

    p_va = sub.add_parser(
        "video-analysis",
        help="Analyze a video and print a creative brief for scoring it",
    )
    _add_global(p_va)
    _add_video_source(p_va)
    p_va.add_argument(
        "--prompt", default=None,
        help="Optional guidance for the analysis, e.g. 'focus on the chase'.",
    )
    p_va.add_argument(
        "--variants", type=int, default=None,
        help="How many independent briefs to author for the same video (1-5). "
             "Billed per brief. Default: 1",
    )
    p_va.add_argument(
        "--mode", default=None, choices=["both", "music", "sfx"],
        help="Which brief to return: both (default) returns a music brief and a "
             "sound-effects brief in one call; music or sfx returns only that "
             "one. Same price for all three.",
    )
    p_va.add_argument(
        "--output", default=None,
        help="Write the brief to this .json file instead of printing it to stdout.",
    )
    p_va.add_argument(
        "--timeout", type=float, default=DEFAULT_WAIT_TIMEOUT,
        help=f"Give up waiting after this many seconds. Default: {DEFAULT_WAIT_TIMEOUT:g}. A timed-out "
             "task may still finish — resume it with `sonilo tasks get <task-id>`.",
    )
    p_va.set_defaults(func=cmd_video_analysis)

    p_dub = sub.add_parser("dubbing", help="Dub a video into other languages")
    _add_global(p_dub)
    _add_video_source(p_dub)
    p_dub.add_argument(
        "--languages", default=None,
        help="Comma-separated target languages. Default: zh_cn,es,fr. "
             "Supported: en, zh_cn, ja, ko, pt, pt_br, es, es_419, de, fr, "
             "it, ru, th, ar, tr, vi, id, ta, ml, kn, gu, pa_in, sd_in, hi. "
             "pt_br is Brazilian Portuguese and es_419 Latin American "
             "Spanish; plain pt and es stay unqualified, as does ar. pa_in "
             "and sd_in are Punjabi and Sindhi as spoken in India, the only "
             "variants available; hi is Hindi.",
    )
    p_dub.add_argument(
        "--no-lipsync", dest="no_lipsync", action="store_true",
        help="Leave the picture completely untouched. By default the speaker's "
             "mouth is re-rendered to match the dubbed speech; with this the "
             "video comes back at its original resolution and frame rate and "
             "only the audio is replaced, so the mouths keep moving to the "
             "original language. Use it for footage with no on-camera speaker, "
             "or when preserving the exact original picture matters more than "
             "matching lip movement.",
    )
    p_dub.add_argument(
        "--ducking", dest="ducking", action="store_true",
        help="Duck the background music/effects bed under the dubbed voice while "
             "it speaks, instead of keeping it at a static level. Off by default.",
    )
    p_dub.add_argument(
        "--no-ducking", dest="no_ducking", action="store_true",
        help="Explicit opt-out. Same as the default; kept so existing "
             "scripts keep working.",
    )
    p_dub.add_argument(
        "--subtitle", dest="subtitle", action="append", default=None,
        metavar="LANG=SOURCE",
        help="Script to speak in one target language, as <language>=<path> or "
             "<language>=<https URL>. Repeat once per language. Scripts are "
             ".srt or .vtt in the TARGET language, not source transcripts.",
    )
    p_dub.add_argument(
        "--export-srt", dest="export_srt", action="store_true",
        help="Return a re-timed .srt per language, aligned to the delivered "
             "audio and keeping your lines verbatim. Written beside each video "
             "(clip.es.mp4 -> clip.es.srt). Requires --subtitle.",
    )
    p_dub.add_argument(
        "--output", default=None,
        help="Filename template; one file is written per language with the code "
             "inserted before the extension (clip.mp4 -> clip.es.mp4). "
             "Default: output.mp4",
    )
    p_dub.add_argument(
        "--timeout", type=float, default=DUBBING_WAIT_TIMEOUT,
        help="Give up waiting after this many seconds. Default: 7200, matching the "
             "backend's own ceiling for a dubbing job. A timed-out "
             "task is still running — resume it with `sonilo tasks wait <task-id>`.",
    )
    p_dub.set_defaults(func=cmd_dubbing)

    p_pr = sub.add_parser(
        "proofread",
        help="Transcribe a video and translate the transcript into editable .srt files",
    )
    _add_global(p_pr)
    _add_video_source(p_pr)
    p_pr.add_argument(
        "--languages", default=None,
        help="Comma-separated target languages to translate the transcript into. "
             "Omit it for the source-language transcript alone. Same codes as "
             "`sonilo dubbing`, so a proofread script can go straight into a dub.",
    )
    p_pr.add_argument(
        "--source-language", dest="source_language", default=None,
        help="Tell transcription which language to expect, which helps on short, "
             "noisy or mixed-language audio. One of the same codes. Omit it to "
             "have the language detected.",
    )
    p_pr.add_argument(
        "--output", default=None,
        help="Filename template, not a single destination: one .srt is written "
             "per language with the code inserted before the extension "
             "(scripts/clip.srt -> scripts/clip.en.srt). Missing directories are "
             "created. Default: proofread.srt",
    )
    p_pr.add_argument(
        "--timeout", type=float, default=DEFAULT_WAIT_TIMEOUT,
        help=f"Give up waiting after this many seconds. Default: {DEFAULT_WAIT_TIMEOUT:g}. A timed-out "
             "task may still finish — resume it with `sonilo tasks wait <task-id>`.",
    )
    p_pr.set_defaults(func=cmd_proofread)

    p_tasks = sub.add_parser("tasks", help="Inspect async tasks")
    _add_global(p_tasks)
    tsub = p_tasks.add_subparsers(dest="tasks_command", metavar="<get|wait>")

    p_get = tsub.add_parser("get", help="Fetch the current state of an async task")
    _add_global(p_get)
    p_get.add_argument("task_id", help="The task id to fetch.")
    p_get.set_defaults(func=cmd_tasks_get)

    p_wait = tsub.add_parser("wait", help="Poll an async task until it finishes")
    _add_global(p_wait)
    p_wait.add_argument("task_id", help="The task id to poll.")
    p_wait.add_argument("--poll-interval", dest="poll_interval", type=float, default=2.0,
                        help="Seconds between polls. Default: 2")
    p_wait.add_argument("--timeout", type=float, default=DEFAULT_WAIT_TIMEOUT,
                        help=f"Give up after this many seconds. Default: {DEFAULT_WAIT_TIMEOUT:g}")
    p_wait.set_defaults(func=cmd_tasks_wait)

    return parser


def main(argv: Optional[List[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.error("missing command (try `sonilo --help`)")
    if getattr(args, "needs_client", True) is False:
        try:
            func(None, args)  # type: ignore[arg-type]
        except LoginError as exc:
            # Expected outcomes — denied, expired, throttled, offline — read as
            # `sonilo: <message>`, never as a traceback.
            _fail(str(exc))
        return
    client = build_client(getattr(args, "api_key", None))
    try:
        func(client, args)
    except APIError as exc:
        # Show the API's error code alongside the message: it is what the
        # docs tell people to branch on, and "(trial_exhausted)" is the
        # difference between "add a payment method" and "retry later".
        _fail(f"{exc}{f' ({exc.code})' if exc.code else ''}")
    except SoniloError as exc:
        _fail(str(exc))
    finally:
        client.close()


if __name__ == "__main__":
    main()
