import io
import json
from urllib.parse import unquote_plus

import httpx
import pytest
import respx

from sonilo_cli.__main__ import format_trial_summary, main

BASE = "https://api.sonilo.com"


def run(argv, api_key="sk-test"):
    full = (["--api-key", api_key] if api_key is not None else []) + argv
    main(full)


@respx.mock
def test_account_prints_json(capsys):
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    run(["account"])
    out = json.loads(capsys.readouterr().out)
    assert out == {"plan": "pro"}


@respx.mock
def test_account_prints_trial_summary_on_stderr(capsys):
    services = {
        "available_services": ["text_to_music", "video_to_music"],
        "rpm_limit": 60,
        "concurrency_limit": 5,
        "discount_factor": 1.0,
        "max_upload_size_mb": 300,
        "trial": {
            "text_to_music": {"granted": 2, "used": 1, "remaining": 1},
            "video_to_music": {"granted": 1, "used": 1, "remaining": 0},
        },
    }
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json=services)
    )
    run(["account"])
    captured = capsys.readouterr()
    # stdout stays parseable JSON; the summary is on stderr.
    assert json.loads(captured.out) == services
    assert captured.err.strip() == (
        "Free trial: text-to-music 1/2 left, video-to-music 0/1 left"
    )


@respx.mock
def test_account_prints_no_summary_without_trial(capsys):
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"available_services": []})
    )
    run(["account"])
    assert capsys.readouterr().err == ""


@respx.mock
def test_account_prints_no_summary_when_no_free_calls_are_granted(capsys):
    # Accounts get a free credit, not free calls, so every `granted` is 0. A
    # "0/0 left" line would read as "you cannot use this".
    services = {
        "available_services": ["text_to_music"],
        "trial": {"text_to_music": {"granted": 0, "used": 0, "remaining": 0}},
    }
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json=services)
    )
    run(["account"])
    captured = capsys.readouterr()
    assert json.loads(captured.out) == services
    assert captured.err == ""


def test_trial_summary_leaves_out_services_without_free_calls():
    assert (
        format_trial_summary(
            {
                "text_to_music": {"granted": 0, "used": 0, "remaining": 0},
                "video_to_music": {"granted": 1, "used": 1, "remaining": 0},
            }
        )
        == "Free trial: video-to-music 0/1 left"
    )


@respx.mock
def test_trial_exhausted_error_shows_the_code(capsys):
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(
            402,
            json={
                "code": "trial_exhausted",
                "message": "You've used your 2 free trial calls for text-to-music.",
            },
        )
    )
    with pytest.raises(SystemExit) as exc:
        run(["account"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "free trial calls for text-to-music" in err
    assert "(trial_exhausted)" in err


@respx.mock
def test_usage_passes_days(capsys):
    route = respx.get(f"{BASE}/v1/account/usage").mock(
        return_value=httpx.Response(200, json={"days": 7})
    )
    run(["usage", "--days", "7"])
    assert route.calls.last.request.url.params["days"] == "7"


def test_missing_api_key_exits_1(capsys, monkeypatch):
    monkeypatch.delenv("SONILO_API_KEY", raising=False)
    with pytest.raises(SystemExit) as exc:
        main(["account"])  # no --api-key, no env
    assert exc.value.code == 1
    assert "no API key" in capsys.readouterr().err


def test_unknown_command_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "frobnicate"])
    assert exc.value.code == 1
    assert "sonilo:" in capsys.readouterr().err


@respx.mock
def test_api_error_has_no_traceback(capsys):
    respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(401, json={"error": {"message": "bad key"}})
    )
    with pytest.raises(SystemExit) as exc:
        run(["account"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("sonilo:")
    assert "Traceback" not in err


def _music_stream_body():
    # Minimal NDJSON stream matching sonilo._streaming.collect_track: an
    # audio_chunk event (base64 "data", decoded by iter_events) followed by
    # the terminal "complete" event. Confirmed against tests/test_streaming.py.
    import base64

    chunk = {"type": "audio_chunk", "data": base64.b64encode(b"ID3xx").decode()}
    done = {"type": "complete"}
    return "\n".join(json.dumps(e) for e in (chunk, done)) + "\n"


@respx.mock
def test_text_to_music_streaming_saves_m4a(tmp_path, capsys):
    respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    out = tmp_path / "song.m4a"
    run(["text-to-music", "--prompt", "lofi", "--duration", "10", "--output", str(out)])
    assert out.read_bytes() == b"ID3xx"
    assert "Wrote" in capsys.readouterr().out


@respx.mock
def test_text_to_music_wav_forces_async(tmp_path):
    submit = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, json={"task_id": "t1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/t1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "t1", "type": "text_to_music", "status": "succeeded",
            "audio": [{"stream_index": 0, "url": "https://r2.example.com/a.wav",
                       "content_type": "audio/wav", "file_size": 3}],
        })
    )
    respx.get("https://r2.example.com/a.wav").mock(
        return_value=httpx.Response(200, content=b"RIF")
    )
    out = tmp_path / "song.wav"
    run(["text-to-music", "--prompt", "lofi", "--duration", "10",
         "--format", "wav", "--output", str(out)])
    # Async path used: a submit POST happened AND polling GET happened.
    assert submit.called
    assert out.read_bytes() == b"RIF"


@respx.mock
def test_text_to_music_variants_forces_async_and_writes_indexed_files(tmp_path):
    submit = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, json={"task_id": "tv1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/tv1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "tv1", "type": "text_to_music", "status": "succeeded",
            "variants_num": 2,
            "audio": [
                {"stream_index": 0, "url": "https://r2.example.com/tv1.0.m4a"},
                {"stream_index": 1, "url": "https://r2.example.com/tv1.1.m4a"},
            ],
        })
    )
    respx.get("https://r2.example.com/tv1.0.m4a").mock(
        return_value=httpx.Response(200, content=b"A0")
    )
    respx.get("https://r2.example.com/tv1.1.m4a").mock(
        return_value=httpx.Response(200, content=b"A1")
    )
    out = tmp_path / "take.m4a"
    run(["text-to-music", "--prompt", "lofi", "--duration", "10",
         "--variants", "2", "--output", str(out)])
    # --variants > 1 must force the async submit-and-poll path, same as --format wav.
    assert submit.called
    body = submit.calls.last.request.content.decode()
    assert "variants_num=2" in body
    assert (tmp_path / "take.0.m4a").read_bytes() == b"A0"
    assert (tmp_path / "take.1.m4a").read_bytes() == b"A1"
    assert not out.exists()


def test_video_to_music_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--prompt", "x"])  # neither --video nor --video-url
    assert exc.value.code == 1


def test_video_to_music_rejects_both_sources():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video", "a.mp4", "--video-url", "http://x/y.mp4"])
    assert exc.value.code == 1


@respx.mock
def test_text_to_sfx_saves_wav(tmp_path):
    respx.post(f"{BASE}/v1/text-to-sfx").mock(
        return_value=httpx.Response(200, json={"task_id": "s1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/s1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "s1", "type": "text_to_sfx", "status": "succeeded",
            "audio": {"url": "https://r2.example.com/s.wav",
                      "content_type": "audio/wav", "file_size": 3},
        })
    )
    respx.get("https://r2.example.com/s.wav").mock(
        return_value=httpx.Response(200, content=b"RIF")
    )
    out = tmp_path / "fx.wav"
    run(["text-to-sfx", "--prompt", "glass break", "--duration", "3", "--output", str(out)])
    assert out.read_bytes() == b"RIF"


@respx.mock
def test_text_to_sfx_format_maps_to_audio_format(tmp_path):
    route = respx.post(f"{BASE}/v1/text-to-sfx").mock(
        return_value=httpx.Response(200, json={"task_id": "s2", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/s2").mock(
        return_value=httpx.Response(200, json={
            "task_id": "s2", "type": "text_to_sfx", "status": "succeeded",
            "audio": {"url": "https://r2.example.com/s.mp3",
                      "content_type": "audio/mpeg", "file_size": 3},
        })
    )
    respx.get("https://r2.example.com/s.mp3").mock(
        return_value=httpx.Response(200, content=b"ID3")
    )
    run(["text-to-sfx", "--prompt", "x", "--duration", "2",
         "--format", "mp3", "--output", str(tmp_path / "fx.mp3")])
    # The request body is form-encoded (per build_sfx_t2s_data/_post_json, and
    # confirmed against tests/test_sfx.py::test_text_to_sfx_submit_posts_form),
    # not JSON. It carries the chosen format under audio_format.
    body = route.calls.last.request.content.decode()
    assert "audio_format=mp3" in body


def test_video_to_sfx_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-sfx", "--prompt", "x"])
    assert exc.value.code == 1


@respx.mock
def test_tasks_get_prints_raw_json(capsys):
    respx.get(f"{BASE}/v1/tasks/abc").mock(
        return_value=httpx.Response(200, json={"task_id": "abc", "status": "processing"})
    )
    run(["tasks", "get", "abc"])
    assert json.loads(capsys.readouterr().out) == {"task_id": "abc", "status": "processing"}


@respx.mock
def test_tasks_wait_polls_until_succeeded(capsys):
    respx.get(f"{BASE}/v1/tasks/abc").mock(
        side_effect=[
            httpx.Response(200, json={"task_id": "abc", "status": "processing"}),
            httpx.Response(200, json={"task_id": "abc", "status": "succeeded"}),
        ]
    )
    run(["tasks", "wait", "abc", "--poll-interval", "0"])
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"


@respx.mock
def test_tasks_wait_failed_exits_1(capsys):
    respx.get(f"{BASE}/v1/tasks/abc").mock(
        return_value=httpx.Response(200, json={"task_id": "abc", "status": "failed"})
    )
    with pytest.raises(SystemExit) as exc:
        run(["tasks", "wait", "abc", "--poll-interval", "0"])
    assert exc.value.code == 1


def test_tasks_unknown_subcommand_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["tasks", "frob", "abc"])
    assert exc.value.code == 1


# --- video-to-sound / video-to-video-sound -------------------------------
#
# Fixture shape confirmed against tests/test_video_to_sound.py::SUCCESS_BODY
# in the SDK repo.

SOUND_SUCCESS_BODY = {
    "task_id": "sd1",
    "type": "video_to_sound",
    "status": "succeeded",
    "output_url": "https://r2.example.com/sound.wav",
    "output_type": "audio",
    "output_bytes": 5,
    "music": {"url": "https://r2.example.com/sound.music.m4a",
              "content_type": "audio/mp4", "file_size": 5},
    "sfx": {"url": "https://r2.example.com/sound.sfx.wav",
            "content_type": "audio/wav", "file_size": 3},
}


def _sound_body(task_id, **overrides):
    return {**SOUND_SUCCESS_BODY, "task_id": task_id, **overrides}


@respx.mock
def test_video_to_sound_saves_combined_output(tmp_path):
    respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd1").mock(
        return_value=httpx.Response(200, json=_sound_body("sd1"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    out = tmp_path / "s.wav"
    run(["video-to-sound", "--video-url", "http://x/y.mp4", "--output", str(out)])
    assert out.read_bytes() == b"MIXED"


@respx.mock
def test_video_to_sound_stem_flag_saves_stems_alongside(tmp_path):
    respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd2", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd2").mock(
        return_value=httpx.Response(200, json=_sound_body("sd2"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    respx.get("https://r2.example.com/sound.music.m4a").mock(
        return_value=httpx.Response(200, content=b"MUSIC")
    )
    respx.get("https://r2.example.com/sound.sfx.wav").mock(
        return_value=httpx.Response(200, content=b"SFX")
    )
    out = tmp_path / "s.wav"
    run(["video-to-sound", "--video-url", "http://x/y.mp4", "--output", str(out),
         "--stem", "music", "--stem", "sfx"])
    assert (tmp_path / "s.music.m4a").read_bytes() == b"MUSIC"
    assert (tmp_path / "s.sfx.wav").read_bytes() == b"SFX"


@respx.mock
def test_video_to_sound_ducking_absent_omits_field(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd3", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd3").mock(
        return_value=httpx.Response(200, json=_sound_body("sd3"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    run(["video-to-sound", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.wav")])
    # ducking is default-OFF server-side, and neither flag was passed, so the
    # CLI must forward `None`, not `False` — the field has to be absent from
    # the form-encoded body (per build_v2s_parts) and let the server decide.
    body = route.calls.last.request.content.decode()
    assert "ducking=" not in body


@respx.mock
@pytest.mark.parametrize(
    "flag, wire",
    [
        # --ducking is the direction that does something now that the server
        # default is off; --no-ducking predates the flip, still parses so
        # existing scripts do not break, and states the default explicitly.
        ("--ducking", "ducking=true"),
        ("--no-ducking", "ducking=false"),
    ],
)
def test_video_to_sound_ducking_flags(tmp_path, flag, wire):
    route = respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd4", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd4").mock(
        return_value=httpx.Response(200, json=_sound_body("sd4"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    run(["video-to-sound", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.wav"), flag])
    body = route.calls.last.request.content.decode()
    assert wire in body


def test_video_to_sound_rejects_both_ducking_flags(tmp_path):
    with pytest.raises(SystemExit):
        run(["video-to-sound", "--video-url", "http://x/y.mp4",
             "--output", str(tmp_path / "s.wav"), "--ducking", "--no-ducking"])


@respx.mock
def test_video_to_sound_preserve_speech_absent_omits_field(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd5", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd5").mock(
        return_value=httpx.Response(200, json=_sound_body("sd5"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    run(["video-to-sound", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.wav")])
    body = route.calls.last.request.content.decode()
    assert "preserve_speech=" not in body


@respx.mock
def test_video_to_sound_preserve_speech_flag_sets_true(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd6", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd6").mock(
        return_value=httpx.Response(200, json=_sound_body("sd6"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    run(["video-to-sound", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.wav"), "--preserve-speech"])
    body = route.calls.last.request.content.decode()
    assert "preserve_speech=true" in body


@respx.mock
def test_video_to_sound_variants_writes_indexed_files_and_stems(tmp_path):
    respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sv1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sv1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "sv1", "type": "video_to_sound", "status": "succeeded",
            "variants_num": 2,
            "output_url": "https://r2.example.com/sv1.0.wav",
            "output_type": "audio", "output_bytes": 5,
            "music": {"url": "https://r2.example.com/sv1.0.music.m4a"},
            "sfx": {"url": "https://r2.example.com/sv1.0.sfx.wav"},
            "outputs": [
                {
                    "variant_index": 0,
                    "output_url": "https://r2.example.com/sv1.0.wav",
                    "output_type": "audio", "output_bytes": 5,
                    "music": {"url": "https://r2.example.com/sv1.0.music.m4a"},
                    "sfx": {"url": "https://r2.example.com/sv1.0.sfx.wav"},
                },
                {
                    "variant_index": 1,
                    "output_url": "https://r2.example.com/sv1.1.wav",
                    "output_type": "audio", "output_bytes": 6,
                    "music": {"url": "https://r2.example.com/sv1.1.music.m4a"},
                    "sfx": {"url": "https://r2.example.com/sv1.1.sfx.wav"},
                },
            ],
        })
    )
    for url, content in [
        ("https://r2.example.com/sv1.0.wav", b"O0"),
        ("https://r2.example.com/sv1.1.wav", b"O1"),
        ("https://r2.example.com/sv1.0.music.m4a", b"M0"),
        ("https://r2.example.com/sv1.1.music.m4a", b"M1"),
    ]:
        respx.get(url).mock(return_value=httpx.Response(200, content=content))
    out = tmp_path / "s.wav"
    run(["video-to-sound", "--video-url", "http://x/y.mp4", "--variants", "2",
         "--output", str(out), "--stem", "music"])
    assert (tmp_path / "s.0.wav").read_bytes() == b"O0"
    assert (tmp_path / "s.1.wav").read_bytes() == b"O1"
    assert (tmp_path / "s.0.music.m4a").read_bytes() == b"M0"
    assert (tmp_path / "s.1.music.m4a").read_bytes() == b"M1"
    assert not out.exists()


@respx.mock
def test_video_to_video_sound_defaults_to_mp4(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    route = respx.post(f"{BASE}/v1/video-to-video-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sd7", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sd7").mock(
        return_value=httpx.Response(200, json=_sound_body(
            "sd7", type="video_to_video_sound", output_type="video",
            output_url="https://r2.example.com/sound.mp4",
        ))
    )
    respx.get("https://r2.example.com/sound.mp4").mock(
        return_value=httpx.Response(200, content=b"MP4DATA")
    )
    run(["video-to-video-sound", "--video-url", "http://x/y.mp4"])
    assert route.called
    assert (tmp_path / "output.mp4").read_bytes() == b"MP4DATA"


def test_video_to_sound_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-sound"])
    assert exc.value.code == 1


def test_video_to_video_sound_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-sound"])
    assert exc.value.code == 1


# --- audio-ducking --------------------------------------------------------
#
# Same flat output_url envelope as video-to-sound, no stems. The result is a
# .wav, or a .mp4 (ducked mix re-muxed in) when the voice input was a video.

DUCKING_SUCCESS_BODY = {
    "task_id": "ad1",
    "type": "audio_ducking",
    "status": "succeeded",
    "output_url": "https://r2.example.com/ducked.wav",
    "output_type": "audio",
    "output_bytes": 5,
}


@respx.mock
def test_audio_ducking_saves_output(tmp_path):
    route = respx.post(f"{BASE}/v1/audio-ducking").mock(
        return_value=httpx.Response(202, json={"task_id": "ad1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/ad1").mock(
        return_value=httpx.Response(200, json=DUCKING_SUCCESS_BODY)
    )
    respx.get("https://r2.example.com/ducked.wav").mock(
        return_value=httpx.Response(200, content=b"DUCKED")
    )
    out = tmp_path / "mix.wav"
    run(["audio-ducking", "--voice-url", "https://x/v.wav",
         "--music-url", "https://x/m.wav", "--output", str(out)])
    assert route.called
    content = route.calls[0].request.content
    assert b"voice_url" in content and b"music_url" in content
    assert out.read_bytes() == b"DUCKED"


@respx.mock
def test_audio_ducking_default_output_follows_result_type(tmp_path, monkeypatch):
    # A video voice input comes back as an mp4; the default output name must
    # follow the result, not assume audio.
    monkeypatch.chdir(tmp_path)
    respx.post(f"{BASE}/v1/audio-ducking").mock(
        return_value=httpx.Response(202, json={"task_id": "ad2", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/ad2").mock(
        return_value=httpx.Response(200, json={
            **DUCKING_SUCCESS_BODY, "task_id": "ad2",
            "output_url": "https://r2.example.com/ducked.mp4",
            "output_type": "video",
        })
    )
    respx.get("https://r2.example.com/ducked.mp4").mock(
        return_value=httpx.Response(200, content=b"MP4DATA")
    )
    run(["audio-ducking", "--voice-url", "https://x/v.mp4",
         "--music-url", "https://x/m.wav"])
    assert (tmp_path / "output.mp4").read_bytes() == b"MP4DATA"


def test_audio_ducking_requires_a_voice_source():
    with pytest.raises(SystemExit) as exc:
        run(["audio-ducking", "--music-url", "https://x/m.wav"])
    assert exc.value.code == 1


def test_audio_ducking_requires_a_music_source():
    with pytest.raises(SystemExit) as exc:
        run(["audio-ducking", "--voice-url", "https://x/v.wav"])
    assert exc.value.code == 1


@respx.mock
def test_audio_ducking_rejects_a_video_music_file(tmp_path, capsys):
    # The API never probes the music input for a video stream, so a video
    # there is mishandled silently — the CLI must refuse before any request.
    music = tmp_path / "background.mp4"
    music.write_bytes(b"m")
    with pytest.raises(SystemExit) as exc:
        run(["audio-ducking", "--voice-url", "https://x/v.wav",
             "--music", str(music)])
    assert exc.value.code == 1
    assert "audio" in capsys.readouterr().err
    assert not respx.calls


def test_cli_identifies_itself_not_the_sdk():
    """CLI traffic must be separable from direct SDK use in analytics."""
    import sonilo_cli
    from sonilo_cli.__main__ import build_client

    client = build_client("sk-test")
    try:
        assert client._http.headers["x-sonilo-client"] == "cli-python"
        assert client._http.headers["x-sonilo-client-version"] == sonilo_cli.__version__
    finally:
        client.close()


DUBBING_BODY = {
    "task_id": "db1",
    "type": "dubbing",
    "status": "succeeded",
    "outputs": {"es": "https://r2/es.mp4", "fr": "https://r2/fr.mp4"},
}


@respx.mock
def test_dubbing_writes_one_file_per_language(tmp_path):
    respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json=DUBBING_BODY)
    )
    respx.get("https://r2/es.mp4").mock(
        return_value=httpx.Response(200, content=b"es-bytes")
    )
    respx.get("https://r2/fr.mp4").mock(
        return_value=httpx.Response(200, content=b"fr-bytes")
    )
    out = tmp_path / "clip.mp4"
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--languages", "es,fr",
        "--output", str(out),
    ])
    assert (tmp_path / "clip.es.mp4").read_bytes() == b"es-bytes"
    assert (tmp_path / "clip.fr.mp4").read_bytes() == b"fr-bytes"


@respx.mock
def test_dubbing_sends_languages_as_a_json_array(tmp_path):
    route = respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "db1", "status": "succeeded",
            "outputs": {"es": "https://r2/es.mp4"},
        })
    )
    respx.get("https://r2/es.mp4").mock(
        return_value=httpx.Response(200, content=b"es-bytes")
    )
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--languages", " es , fr ",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    # With no file part the request body is form-urlencoded, so the JSON
    # array arrives percent-encoded (spaces as `+`, quotes as `%22`, etc.).
    # Decode before checking for the literal JSON array string.
    body = unquote_plus(route.calls.last.request.content.decode())
    assert '["es", "fr"]' in body


def test_dubbing_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "dubbing"])
    assert exc.value.code == 1


@respx.mock
def test_dubbing_non_https_url_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "dubbing", "--video-url", "http://x/v.mp4"])
    assert exc.value.code == 1
    assert "https" in capsys.readouterr().err


@respx.mock
def test_dubbing_without_languages_omits_the_field(tmp_path):
    route = respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "db1", "status": "succeeded",
            "outputs": {"es": "https://r2/es.mp4"},
        })
    )
    respx.get("https://r2/es.mp4").mock(
        return_value=httpx.Response(200, content=b"es-bytes")
    )
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    # Omitting --languages must not send a `languages` field at all — the
    # server default (["zh_cn", "es", "fr"]) only applies when the field is
    # absent. Sending `languages=[]` or the string "None" would silently
    # override that default with something else.
    assert b"languages" not in route.calls.last.request.content


# --- dubbing ducking -------------------------------------------------------


def _stub_plain_dubbing():
    route = respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "db1", "status": "succeeded",
            "outputs": {"es": "https://r2/es.mp4"},
        })
    )
    respx.get("https://r2/es.mp4").mock(
        return_value=httpx.Response(200, content=b"es-bytes")
    )
    return route


@respx.mock
@pytest.mark.parametrize(
    "flags, wire",
    [
        # ducking is default-OFF server-side, so each flag is only ever sent
        # to change that default.
        (["--ducking"], "ducking=true"),
        (["--no-ducking"], "ducking=false"),
    ],
)
def test_dubbing_ducking_flags(tmp_path, flags, wire):
    route = _stub_plain_dubbing()
    run([
        "dubbing", "--video-url", "https://x/v.mp4",
        "--output", str(tmp_path / "clip.mp4"),
    ] + flags)
    assert wire in unquote_plus(route.calls.last.request.content.decode())


@respx.mock
def test_dubbing_omits_ducking_when_unset(tmp_path):
    route = _stub_plain_dubbing()
    run([
        "dubbing", "--video-url", "https://x/v.mp4",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    # Absent must stay absent: the server default (ducking off) only applies
    # when the field is not sent at all.
    assert "ducking=" not in route.calls.last.request.content.decode()


def test_dubbing_rejects_both_ducking_flags(tmp_path):
    with pytest.raises(SystemExit) as exc:
        run(["dubbing", "--video-url", "https://x/v.mp4",
             "--output", str(tmp_path / "clip.mp4"), "--ducking", "--no-ducking"])
    # The helper's own message, not argparse's: matching only the exit would
    # also pass against a build with neither flag defined.
    assert "pass at most one of --ducking or --no-ducking" in str(exc.value)


# --- dubbing subtitles ----------------------------------------------------

SUBTITLED_BODY = {
    "task_id": "db1",
    "type": "dubbing",
    "status": "succeeded",
    "outputs": {"es": "https://r2/es.mp4", "fr": "https://r2/fr.mp4"},
    # fr's export was blocked: its video is still delivered, with no .srt.
    "subtitles": {"es": "https://r2/es.srt"},
    "subtitle_export": {
        # The pipeline stores numbers as strings, so the loss arrives as one.
        "es": {"status": "exported", "alignment_loss": "0.6305176995017312"},
        "fr": {"status": "blocked", "error": "alignment failed"},
    },
}


def _stub_subtitled_dubbing():
    route = respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json=SUBTITLED_BODY)
    )
    for language in ("es", "fr"):
        respx.get(f"https://r2/{language}.mp4").mock(
            return_value=httpx.Response(200, content=f"{language}-bytes".encode())
        )
    respx.get("https://r2/es.srt").mock(
        return_value=httpx.Response(200, content=b"1\nhola\n")
    )
    return route


@respx.mock
def test_dubbing_sends_subtitle_urls(tmp_path):
    route = _stub_subtitled_dubbing()
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--languages", "es,fr",
        "--subtitle", "es=https://x/es.srt",
        "--subtitle", "fr=https://x/fr.vtt",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "subtitles[es]=https://x/es.srt" in body
    assert "subtitles[fr]=https://x/fr.vtt" in body


@respx.mock
def test_dubbing_uploads_local_subtitle_files(tmp_path):
    route = _stub_subtitled_dubbing()
    script = tmp_path / "spanish.srt"
    script.write_text("1\n")
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--languages", "es,fr",
        "--subtitle", f"es={script}",
        "--subtitle", "fr=https://x/fr.vtt",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    body = route.calls.last.request.content.decode(errors="replace")
    assert 'name="subtitles[es]"' in body
    assert 'filename="spanish.srt"' in body


@respx.mock
def test_dubbing_export_srt_writes_the_srt_beside_each_video(tmp_path, capsys):
    _stub_subtitled_dubbing()
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--languages", "es,fr",
        "--subtitle", "es=https://x/es.srt",
        "--subtitle", "fr=https://x/fr.vtt",
        "--export-srt",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    assert (tmp_path / "clip.es.mp4").read_bytes() == b"es-bytes"
    assert (tmp_path / "clip.es.srt").read_bytes() == b"1\nhola\n"
    # fr's export was blocked, so there is a video but no .srt for it.
    assert (tmp_path / "clip.fr.mp4").exists()
    assert not (tmp_path / "clip.fr.srt").exists()
    out = capsys.readouterr().out
    assert "Subtitle es: exported (alignment loss 0.631)" in out
    assert "Subtitle fr: blocked" in out


@respx.mock
def test_dubbing_export_srt_tolerates_a_numeric_alignment_loss(tmp_path, capsys):
    respx.post(f"{BASE}/v1/dubbing").mock(
        return_value=httpx.Response(202, json={"task_id": "db1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/db1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "db1", "status": "succeeded",
            "outputs": {"es": "https://r2/es.mp4"},
            "subtitles": {"es": "https://r2/es.srt"},
            "subtitle_export": {"es": {"status": "exported", "alignment_loss": 0.25}},
        })
    )
    respx.get("https://r2/es.mp4").mock(
        return_value=httpx.Response(200, content=b"es-bytes")
    )
    respx.get("https://r2/es.srt").mock(
        return_value=httpx.Response(200, content=b"1\nhola\n")
    )
    run([
        "dubbing",
        "--video-url", "https://x/v.mp4",
        "--subtitle", "es=https://x/es.srt",
        "--export-srt",
        "--output", str(tmp_path / "clip.mp4"),
    ])
    assert "Subtitle es: exported (alignment loss 0.250)" in capsys.readouterr().out


def test_dubbing_export_srt_refuses_an_srt_output_template(capsys, tmp_path):
    """Both files come from one template and the subtitle is written second, so
    an .srt template would silently overwrite the dubbed video."""
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "dubbing", "--video-url", "https://x/v.mp4",
            "--subtitle", "es=https://x/es.srt", "--export-srt",
            "--output", str(tmp_path / "clip.SRT"),
        ])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "--export-srt would overwrite" in err
    assert not (tmp_path / "clip.es.SRT").exists()


def test_dubbing_export_srt_without_a_subtitle_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "dubbing",
            "--video-url", "https://x/v.mp4", "--export-srt",
        ])
    assert exc.value.code == 1
    assert "--subtitle" in capsys.readouterr().err


def test_dubbing_rejects_a_subtitle_without_a_language(capsys):
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "dubbing",
            "--video-url", "https://x/v.mp4", "--subtitle", "spanish.srt",
        ])
    assert exc.value.code == 1
    # Match our own message, not just the flag name: argparse's "unrecognized
    # arguments" error quotes the flag too, so a laxer assertion would pass
    # against a build where --subtitle does not exist at all.
    err = capsys.readouterr().err
    assert "--subtitle needs <language>=<path-or-url>" in err
    assert "'spanish.srt'" in err


def test_dubbing_rejects_the_same_language_twice(capsys):
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "dubbing", "--video-url", "https://x/v.mp4",
            "--subtitle", "es=a.srt", "--subtitle", "es=b.srt",
        ])
    assert exc.value.code == 1
    assert "twice" in capsys.readouterr().err


@respx.mock
def test_dubbing_rejects_a_subtitle_that_is_not_srt_or_vtt(tmp_path, capsys):
    route = respx.post(f"{BASE}/v1/dubbing")
    script = tmp_path / "es.txt"
    script.write_text("hola")
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "dubbing",
            "--video-url", "https://x/v.mp4", "--subtitle", f"es={script}",
        ])
    assert exc.value.code == 1
    assert "'es.txt' must be .srt or .vtt" in capsys.readouterr().err
    assert not route.called


# --- proofread -------------------------------------------------------------

PROOFREAD_BODY = {
    "task_id": "pr1",
    "type": "proofread",
    "status": "succeeded",
    "duration_seconds": 206.32,
    "source_language": "en",
    "subtitles": {"en": "https://r2/en.srt", "fr": "https://r2/fr.srt"},
    "cue_count": 65,
    "warnings": {
        "fr": [
            {
                "cue": 33,
                "code": "high_text_speed",
                "severity": "warning",
                "characters_per_second": 26.92,
            }
        ]
    },
}


def _stub_proofread(body=None):
    route = respx.post(f"{BASE}/v1/proofread").mock(
        return_value=httpx.Response(202, json={"task_id": "pr1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/pr1").mock(
        return_value=httpx.Response(200, json=body or PROOFREAD_BODY)
    )
    for language in (body or PROOFREAD_BODY)["subtitles"]:
        respx.get(f"https://r2/{language}.srt").mock(
            return_value=httpx.Response(200, content=f"{language}-bytes".encode())
        )
    return route


@respx.mock
def test_proofread_writes_one_srt_per_language(tmp_path, capsys):
    """--output is a template, the same one dubbing uses: the language code is
    inserted before the extension, and the directory is created."""
    _stub_proofread()
    run([
        "proofread",
        "--video-url", "https://x/v.mp4",
        "--languages", "fr",
        "--output", str(tmp_path / "scripts" / "clip.srt"),
    ])
    # The detected source language comes back alongside the requested target,
    # so a one-language request still writes two files.
    assert (tmp_path / "scripts" / "clip.en.srt").read_bytes() == b"en-bytes"
    assert (tmp_path / "scripts" / "clip.fr.srt").read_bytes() == b"fr-bytes"
    out = capsys.readouterr().out
    assert "Source language: en" in out
    assert "Cues: 65" in out


@respx.mock
def test_proofread_prints_the_warnings(tmp_path, capsys):
    _stub_proofread()
    run([
        "proofread", "--video-url", "https://x/v.mp4",
        "--languages", "fr", "--output", str(tmp_path / "clip.srt"),
    ])
    out = capsys.readouterr().out
    assert "Warning fr: high_text_speed (warning) at cue 33" in out
    # The code's own measurement is printed with it, not dropped.
    assert "characters_per_second=26.92" in out


@respx.mock
def test_proofread_sends_languages_as_a_json_array(tmp_path):
    route = _stub_proofread()
    run([
        "proofread", "--video-url", "https://x/v.mp4",
        "--languages", " fr , en ", "--output", str(tmp_path / "clip.srt"),
    ])
    body = unquote_plus(route.calls.last.request.content.decode())
    assert '["fr", "en"]' in body


@respx.mock
def test_proofread_without_languages_omits_the_field(tmp_path):
    route = _stub_proofread({
        "task_id": "pr1", "status": "succeeded",
        "source_language": "en",
        "subtitles": {"en": "https://r2/en.srt"},
    })
    run([
        "proofread", "--video-url", "https://x/v.mp4",
        "--output", str(tmp_path / "clip.srt"),
    ])
    # Omitting --languages asks for the transcript alone; sending the field at
    # all would be a different request.
    assert b"languages" not in route.calls.last.request.content
    assert (tmp_path / "clip.en.srt").exists()


@respx.mock
def test_proofread_sends_source_language(tmp_path):
    route = _stub_proofread()
    run([
        "proofread", "--video-url", "https://x/v.mp4",
        "--source-language", "en", "--output", str(tmp_path / "clip.srt"),
    ])
    assert "source_language=en" in unquote_plus(route.calls.last.request.content.decode())


@respx.mock
def test_proofread_output_without_an_extension_still_gets_srt(tmp_path):
    """The shared template transform defaults an extension-less value to
    dubbing's .mp4; proofread has to override that or name subtitles after a
    video container."""
    _stub_proofread()
    run([
        "proofread", "--video-url", "https://x/v.mp4", "--languages", "fr",
        "--output", str(tmp_path / "interview"),
    ])
    assert (tmp_path / "interview.fr.srt").exists()
    assert not (tmp_path / "interview.fr.mp4").exists()


@respx.mock
def test_proofread_default_output_template(tmp_path, monkeypatch):
    """With no --output the files land beside the caller as proofread.<lang>.srt,
    the way dubbing defaults to output.mp4."""
    _stub_proofread()
    monkeypatch.chdir(tmp_path)
    run(["proofread", "--video-url", "https://x/v.mp4", "--languages", "fr"])
    assert (tmp_path / "proofread.en.srt").exists()
    assert (tmp_path / "proofread.fr.srt").exists()


def test_proofread_requires_a_video_source(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "proofread"])
    assert exc.value.code == 1
    # Assert the message too: a bare exit code would also pass if argparse
    # bailed out for some unrelated reason.
    assert "--video" in capsys.readouterr().err


@respx.mock
def test_proofread_non_https_url_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "proofread", "--video-url", "http://x/v.mp4"])
    assert exc.value.code == 1
    assert "https" in capsys.readouterr().err


@respx.mock
def test_proofread_empty_languages_value_exits_1(capsys):
    with pytest.raises(SystemExit) as exc:
        main([
            "--api-key", "sk-test", "proofread",
            "--video-url", "https://x/v.mp4", "--languages", " , ",
        ])
    assert exc.value.code == 1
    assert "--languages" in capsys.readouterr().err


# --- --segments -----------------------------------------------------------
#
# The two shapes are not interchangeable: music segments are
# {start, prompt, label?} and SFX segments are {start, end, prompt}. Both are
# sent as a JSON string inside the form-encoded body (see
# sonilo._requests.build_v2m_parts), so assertions decode the body first.

MUSIC_SEGMENTS = [{"start": 0, "label": "intro", "prompt": "airy pads"}]
SFX_SEGMENTS = [{"start": 0, "end": 5, "prompt": "footsteps on gravel"}]


def _sent_segments(route):
    """The `segments` value as it left the CLI, decoded back to Python."""
    body = unquote_plus(route.calls.last.request.content.decode())
    for field in body.split("&"):
        name, _, value = field.partition("=")
        if name == "segments":
            return json.loads(value)
    return None


@respx.mock
def test_segments_inline_json_reaches_the_request_body(tmp_path):
    route = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    run(["text-to-music", "--prompt", "lofi", "--duration", "30",
         "--segments", json.dumps(MUSIC_SEGMENTS),
         "--output", str(tmp_path / "song.m4a")])
    assert _sent_segments(route) == MUSIC_SEGMENTS


@respx.mock
def test_segments_from_a_file(tmp_path):
    route = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    src = tmp_path / "segments.json"
    src.write_text(json.dumps(MUSIC_SEGMENTS))
    run(["text-to-music", "--prompt", "lofi", "--duration", "30",
         "--segments", f"@{src}", "--output", str(tmp_path / "song.m4a")])
    assert _sent_segments(route) == MUSIC_SEGMENTS


@respx.mock
def test_segments_from_stdin(tmp_path, monkeypatch):
    route = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(MUSIC_SEGMENTS)))
    run(["text-to-music", "--prompt", "lofi", "--duration", "30",
         "--segments", "@-", "--output", str(tmp_path / "song.m4a")])
    assert _sent_segments(route) == MUSIC_SEGMENTS


@respx.mock
def test_sfx_segments_reach_the_request_body(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-sound").mock(
        return_value=httpx.Response(200, json={"task_id": "sg1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/sg1").mock(
        return_value=httpx.Response(200, json=_sound_body("sg1"))
    )
    respx.get("https://r2.example.com/sound.wav").mock(
        return_value=httpx.Response(200, content=b"MIXED")
    )
    run(["video-to-sound", "--video-url", "http://x/y.mp4",
         "--segments", json.dumps(SFX_SEGMENTS),
         "--output", str(tmp_path / "s.wav")])
    assert _sent_segments(route) == SFX_SEGMENTS


@respx.mock
def test_omitting_segments_sends_no_segments_field(tmp_path):
    route = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    run(["text-to-music", "--prompt", "lofi", "--duration", "30",
         "--output", str(tmp_path / "song.m4a")])
    # Not `segments=[]` and not the string "None" — the field must be absent,
    # exactly as --languages is for dubbing.
    assert b"segments" not in route.calls.last.request.content


def test_segments_unknown_keys_pass_through(tmp_path):
    """A field the API adds later must not need a CLI release to be usable."""
    from sonilo_cli.__main__ import MUSIC_SHAPE, parse_segments

    value = [{"start": 0, "prompt": "pads", "intensity": 0.4}]
    assert parse_segments(json.dumps(value), MUSIC_SHAPE, "text-to-music") == value


def test_segments_malformed_json_names_the_source(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4",
             "--segments", "[{start: 0}]"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("sonilo:")
    assert "--segments" in err  # the offending source
    assert "Expecting" in err  # the parser's own complaint
    assert "Traceback" not in err


def test_segments_malformed_json_from_a_file_names_the_file(tmp_path, capsys):
    src = tmp_path / "segments.json"
    src.write_text("{oops")
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4", "--segments", f"@{src}"])
    assert exc.value.code == 1
    assert str(src) in capsys.readouterr().err


def test_segments_malformed_json_from_stdin_names_stdin(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("{oops"))
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4", "--segments", "@-"])
    assert exc.value.code == 1
    # "stdin", not "standard input" — the Node CLI says stdin.
    assert "could not parse segments from stdin:" in capsys.readouterr().err


def test_segments_unreadable_file_exits_1(tmp_path, capsys):
    missing = tmp_path / "nope.json"
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4", "--segments", f"@{missing}"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert str(missing) in err
    assert "Traceback" not in err


def test_segments_must_be_a_list(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4",
             "--segments", '{"start": 0, "prompt": "pads"}'])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "JSON array" in err
    assert "{start, prompt, label?}" in err


def test_segments_must_not_be_empty(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4", "--segments", "[]"])
    assert exc.value.code == 1
    assert "empty array" in capsys.readouterr().err


def test_segments_elements_must_be_objects(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4", "--segments", '["intro"]'])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "video-to-music segments take {start, prompt, label?}" in err
    assert "element 0 is not an object" in err


def test_segments_element_errors_name_the_offending_index(capsys):
    """Indices are 0-based, and point at the bad element rather than always
    reporting the first — matching the Node CLI, so the two agree."""
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4",
             "--segments", '[{"start": 0, "prompt": "a"}, {"start": 5, "prompt": "b"}, "oops"]'])
    assert exc.value.code == 1
    assert "element 2 is not an object" in capsys.readouterr().err


def test_music_command_rejects_sfx_shaped_segments(capsys):
    """The predictable mistake, in the direction that is hardest to spot: the
    music shape's required fields are all present, so only the foreign `end`
    key gives it away."""
    with pytest.raises(SystemExit) as exc:
        run(["video-to-music", "--video-url", "http://x/y.mp4",
             "--segments", json.dumps(SFX_SEGMENTS)])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    # Naming both the expected shape and the keys actually given is what makes
    # this self-correcting without a docs lookup.
    assert "video-to-music segments take {start, prompt, label?}" in err
    assert "got an object with keys start, end, prompt" in err


def test_sfx_command_rejects_music_shaped_segments(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-sfx", "--video-url", "http://x/y.mp4",
             "--segments", json.dumps(MUSIC_SEGMENTS)])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "video-to-sfx segments take {start, end, prompt}" in err
    assert "got an object with keys start, label, prompt" in err


def test_segments_field_types_are_checked(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-sfx", "--video-url", "http://x/y.mp4",
             "--segments", '[{"start": 0, "end": "5", "prompt": "thud"}]'])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "video-to-sfx segments take {start, end, prompt}" in err
    assert '"end" must be a number (element 0)' in err


def test_segments_field_type_errors_name_the_offending_index(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-sfx", "--video-url", "http://x/y.mp4",
             "--segments", '[{"start": 0, "end": 5, "prompt": "a"},'
                           ' {"start": 5, "end": 9, "prompt": 7}]'])
    assert exc.value.code == 1
    assert '"prompt" must be a string (element 1)' in capsys.readouterr().err


def test_segments_semantic_rules_are_left_to_the_server():
    """Spacing, the label enum, the first segment's start and item caps are
    server-side rules; duplicating them here would drift. Shape-valid input
    must pass client-side however implausible it looks."""
    from sonilo_cli.__main__ import MUSIC_SHAPE, parse_segments

    value = [{"start": 900, "prompt": "x", "label": "not-in-the-enum"},
             {"start": 901, "prompt": "y"}]
    assert parse_segments(json.dumps(value), MUSIC_SHAPE, "text-to-music") == value


@pytest.mark.parametrize(
    "command",
    ["text-to-music", "video-to-music", "video-to-sfx", "video-to-video-sfx",
     "video-to-sound", "video-to-video-sound"],
)
def test_segments_help_shows_all_three_value_forms(command, capsys):
    with pytest.raises(SystemExit):
        main([command, "--help"])
    help_text = capsys.readouterr().out
    assert "--segments" in help_text
    assert "@FILE" in help_text
    assert "@-" in help_text


@pytest.mark.parametrize("command", ["text-to-sfx"])
def test_commands_without_segments_reject_the_flag(command, capsys):
    """text-to-sfx takes no segments in the SDK, so the CLI must not offer it.
    The other segment-less endpoint, video-to-video-music, is covered by
    test_video_to_video_music_rejects_segments (it takes no --duration)."""
    with pytest.raises(SystemExit) as exc:
        run([command, "--prompt", "x", "--duration", "3", "--segments", "[]"])
    assert exc.value.code == 1
    assert "unrecognized arguments" in capsys.readouterr().err


# --- video-to-video-music / video-to-video-sfx ---------------------------
#
# Both return the source picture with the generated audio muxed in, so the
# task body carries a single `video` object rather than `audio`/`output_url`
# (shape confirmed against tests/test_video_to_video.py in the SDK repo).


def _video_body(task_id, task_type):
    return {
        "task_id": task_id,
        "type": task_type,
        "status": "succeeded",
        "video": {"url": f"https://r2.example.com/{task_id}.mp4",
                  "content_type": "video/mp4", "file_size": 7},
        "duration_seconds": 4.0,
    }


def _mock_video_task(endpoint, task_id, task_type, content=b"MP4DATA"):
    """Wire up submit + poll + download for one video-returning endpoint."""
    route = respx.post(f"{BASE}/v1/{endpoint}").mock(
        return_value=httpx.Response(202, json={"task_id": task_id, "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/{task_id}").mock(
        return_value=httpx.Response(200, json=_video_body(task_id, task_type))
    )
    respx.get(f"https://r2.example.com/{task_id}.mp4").mock(
        return_value=httpx.Response(200, content=content)
    )
    return route


@respx.mock
def test_video_to_video_music_saves_the_scored_video(tmp_path):
    route = _mock_video_task("video-to-video-music", "vm1", "video_to_video_music")
    out = tmp_path / "scored.mp4"
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--prompt", "tense synths", "--output", str(out)])
    assert route.called
    assert out.read_bytes() == b"MP4DATA"
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "video_url=http://x/y.mp4" in body
    assert "prompt=tense synths" in body


@respx.mock
def test_video_to_video_music_defaults_to_mp4(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _mock_video_task("video-to-video-music", "vm2", "video_to_video_music")
    run(["video-to-video-music", "--video-url", "http://x/y.mp4"])
    assert (tmp_path / "output.mp4").read_bytes() == b"MP4DATA"


@respx.mock
def test_video_to_video_music_flags_reach_the_request_body(tmp_path):
    route = _mock_video_task("video-to-video-music", "vm3", "video_to_video_music")
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--preserve-speech", "--isolate-vocals", "--output", str(tmp_path / "s.mp4")])
    body = route.calls.last.request.content.decode()
    assert "preserve_speech=true" in body
    assert "isolate_vocals=true" in body


@respx.mock
def test_video_to_video_music_unset_flags_are_omitted(tmp_path):
    route = _mock_video_task("video-to-video-music", "vm4", "video_to_video_music")
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.mp4")])
    # Unset switches must forward None, not False, so the server default
    # stands — same rule as --no-ducking on the sound commands.
    body = route.calls.last.request.content.decode()
    assert "preserve_speech=" not in body
    assert "isolate_vocals=" not in body
    assert "prompt=" not in body


def test_video_to_video_music_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-music", "--prompt", "x"])
    assert exc.value.code == 1


def test_video_to_video_music_rejects_both_sources():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-music", "--video", "a.mp4", "--video-url", "http://x/y.mp4"])
    assert exc.value.code == 1


@respx.mock
def test_video_to_video_music_variants_writes_indexed_files(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-video-music").mock(
        return_value=httpx.Response(202, json={"task_id": "vm5", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/vm5").mock(
        return_value=httpx.Response(200, json={
            "task_id": "vm5", "type": "video_to_video_music", "status": "succeeded",
            "variants_num": 2,
            "videos": [
                {"url": "https://r2.example.com/vm5.0.mp4"},
                {"url": "https://r2.example.com/vm5.1.mp4"},
            ],
            "video": {"url": "https://r2.example.com/vm5.0.mp4"},
        })
    )
    respx.get("https://r2.example.com/vm5.0.mp4").mock(
        return_value=httpx.Response(200, content=b"V0")
    )
    respx.get("https://r2.example.com/vm5.1.mp4").mock(
        return_value=httpx.Response(200, content=b"V1")
    )
    out = tmp_path / "scored.mp4"
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--variants", "2", "--output", str(out)])
    assert (tmp_path / "scored.0.mp4").read_bytes() == b"V0"
    assert (tmp_path / "scored.1.mp4").read_bytes() == b"V1"
    assert not out.exists()
    body = route.calls.last.request.content.decode()
    assert "variants_num=2" in body


def test_video_to_video_music_rejects_segments(capsys):
    """The endpoint scores the whole clip in one pass — the SDK resource takes
    no `segments`, so the CLI must not offer the flag."""
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-music", "--video-url", "http://x/y.mp4", "--segments", "[]"])
    assert exc.value.code == 1
    assert "unrecognized arguments" in capsys.readouterr().err


@respx.mock
def test_video_to_video_sfx_saves_the_scored_video(tmp_path):
    route = _mock_video_task("video-to-video-sfx", "vf1", "video_to_video_sfx")
    out = tmp_path / "scored.mp4"
    run(["video-to-video-sfx", "--video-url", "http://x/y.mp4",
         "--prompt", "footsteps", "--output", str(out)])
    assert route.called
    assert out.read_bytes() == b"MP4DATA"
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "video_url=http://x/y.mp4" in body
    assert "prompt=footsteps" in body


@respx.mock
def test_video_to_video_sfx_defaults_to_mp4(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _mock_video_task("video-to-video-sfx", "vf2", "video_to_video_sfx")
    run(["video-to-video-sfx", "--video-url", "http://x/y.mp4"])
    assert (tmp_path / "output.mp4").read_bytes() == b"MP4DATA"


@respx.mock
def test_video_to_video_sfx_segments_reach_the_request_body(tmp_path):
    route = _mock_video_task("video-to-video-sfx", "vf3", "video_to_video_sfx")
    run(["video-to-video-sfx", "--video-url", "http://x/y.mp4",
         "--segments", json.dumps(SFX_SEGMENTS), "--output", str(tmp_path / "s.mp4")])
    assert _sent_segments(route) == SFX_SEGMENTS


@respx.mock
def test_video_to_video_sfx_omitting_segments_sends_no_field(tmp_path):
    route = _mock_video_task("video-to-video-sfx", "vf4", "video_to_video_sfx")
    run(["video-to-video-sfx", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.mp4")])
    assert b"segments" not in route.calls.last.request.content


def test_video_to_video_sfx_rejects_music_shaped_segments(capsys):
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-sfx", "--video-url", "http://x/y.mp4",
             "--segments", json.dumps(MUSIC_SEGMENTS)])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "video-to-video-sfx segments take {start, end, prompt}" in err
    assert "got an object with keys start, label, prompt" in err


def test_video_to_video_sfx_requires_a_video_source():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-sfx", "--prompt", "x"])
    assert exc.value.code == 1


def test_video_to_video_sfx_rejects_both_sources():
    with pytest.raises(SystemExit) as exc:
        run(["video-to-video-sfx", "--video", "a.mp4", "--video-url", "http://x/y.mp4"])
    assert exc.value.code == 1


@pytest.mark.parametrize("command", ["video-to-music", "video-to-video-music"])
def test_isolate_vocals_is_documented_as_an_alias(command, capsys):
    """Both endpoints OR the two fields into one behaviour server-side
    (video_to_music.py: `isolate_vocals = bool(preserve_speech) or
    bool(isolate_vocals)`; video_to_video.py: `keep_speech = bool(...) or
    bool(...)`), so the help must not present --isolate-vocals as a separate
    feature. On video-to-video-music there is no stem at all — the result is
    a single muxed video."""
    with pytest.raises(SystemExit):
        main([command, "--help"])
    help_text = capsys.readouterr().out
    assert "Legacy alias for --preserve-speech" in help_text
    assert "vocals-only stem" not in help_text


@pytest.mark.parametrize(
    "command", ["video-to-video-music", "video-to-video-sfx"]
)
def test_video_to_video_commands_are_listed_in_top_level_help(command, capsys):
    """Both are documented publicly as `sonilo <command>`, so they have to be
    discoverable from `sonilo --help`, not just by knowing the name."""
    with pytest.raises(SystemExit):
        main(["--help"])
    assert command in capsys.readouterr().out


# --- --prompt-influence -------------------------------------------------------
#
# Only video-to-music and video-to-video-music offer the flag — the API
# accepts prompt_influence nowhere else. Unset forwards None (field absent,
# API default 0.5 stands); 0 is a real value and must be sent as 0.0.


@respx.mock
def test_video_to_music_prompt_influence_rides_the_streaming_path(tmp_path):
    """prompt_influence is a generation parameter, valid on stream and async
    alike, so unlike --format wav it must NOT force the async path."""
    route = respx.post(f"{BASE}/v1/video-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    run(["video-to-music", "--video-url", "http://x/y.mp4",
         "--prompt-influence", "0.8", "--output", str(tmp_path / "song.m4a")])
    body = route.calls.last.request.content.decode()
    assert "prompt_influence=0.8" in body


@respx.mock
def test_video_to_music_prompt_influence_zero_is_sent(tmp_path):
    """0 means "let the video lead entirely" — a real request, distinct from
    unset, so it goes on the wire (as 0.0: argparse's float parse)."""
    route = respx.post(f"{BASE}/v1/video-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    run(["video-to-music", "--video-url", "http://x/y.mp4",
         "--prompt-influence", "0", "--output", str(tmp_path / "song.m4a")])
    body = route.calls.last.request.content.decode()
    assert "prompt_influence=0.0" in body


@respx.mock
def test_video_to_music_omits_prompt_influence_when_unset(tmp_path):
    route = respx.post(f"{BASE}/v1/video-to-music").mock(
        return_value=httpx.Response(200, text=_music_stream_body())
    )
    run(["video-to-music", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "song.m4a")])
    # Absent, not "None" and not an explicit 0.5 pinning the API's default.
    assert b"prompt_influence" not in route.calls.last.request.content


@respx.mock
def test_video_to_video_music_prompt_influence_reaches_the_request_body(tmp_path):
    route = _mock_video_task("video-to-video-music", "vmpi1", "video_to_video_music")
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--prompt-influence", "0.3", "--output", str(tmp_path / "s.mp4")])
    body = route.calls.last.request.content.decode()
    assert "prompt_influence=0.3" in body


@respx.mock
def test_video_to_video_music_omits_prompt_influence_when_unset(tmp_path):
    route = _mock_video_task("video-to-video-music", "vmpi2", "video_to_video_music")
    run(["video-to-video-music", "--video-url", "http://x/y.mp4",
         "--output", str(tmp_path / "s.mp4")])
    assert b"prompt_influence" not in route.calls.last.request.content


# ---------- credential resolution order ----------
#
# These bypass run(), which always injects --api-key: the whole point is which
# source wins when more than one is present.

from sonilo_cli import credentials as _store  # noqa: E402


def _store_credential(api_key="sk-stored", expires_at="2099-01-01T00:00:00Z", base=BASE):
    _store.write_credential(
        base,
        {
            "api_key": api_key,
            "key_id": "key-1",
            "account_id": "acct-1",
            "account_name": "Acme",
            "expires_at": expires_at,
            "created_at": "2026-08-11T04:12:00Z",
            "created_by": "sonilo-cli-py/0.11.0",
        },
    )


@respx.mock
def test_flag_beats_env_var_and_stored_credential(monkeypatch):
    monkeypatch.setenv("SONILO_API_KEY", "sk-env")
    _store_credential()
    route = respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    main(["--api-key", "sk-flag", "account"])
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-flag"


@respx.mock
def test_env_var_beats_stored_credential(monkeypatch):
    """The compatibility guarantee: anyone exporting SONILO_API_KEY today keeps
    exactly the behaviour they have after this feature ships."""
    monkeypatch.setenv("SONILO_API_KEY", "sk-env")
    _store_credential()
    route = respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    main(["account"])
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-env"


@respx.mock
def test_stored_credential_is_used_when_nothing_else_is_set():
    _store_credential()
    route = respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    main(["account"])
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-stored"


@respx.mock
def test_no_credential_at_all_names_all_three_ways_in(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["account"])
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "sonilo login" in err
    assert "--api-key" in err
    assert "SONILO_API_KEY" in err


@respx.mock
def test_expired_credential_fails_before_any_request(capsys):
    _store_credential(expires_at="2020-01-01T00:00:00Z")
    route = respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    with pytest.raises(SystemExit) as excinfo:
        main(["account"])
    assert excinfo.value.code == 1
    assert "expired" in capsys.readouterr().err
    # No point spending a round trip on a key we already know is dead.
    assert not route.called


@respx.mock
def test_credential_is_matched_to_the_configured_api_url(monkeypatch, capsys):
    """A staging SONILO_API_URL must not pick up the production sign-in."""
    _store_credential(api_key="sk-prod", base=BASE)
    monkeypatch.setenv("SONILO_API_URL", "https://api.staging.sonilo.com")
    with pytest.raises(SystemExit):
        main(["account"])
    assert "sonilo login" in capsys.readouterr().err


@respx.mock
def test_empty_env_var_falls_through_to_the_credential(monkeypatch):
    """SONILO_API_KEY="" is unset in every practical sense; treating it as a
    key would fail the request with an empty Bearer instead."""
    monkeypatch.setenv("SONILO_API_KEY", "")
    _store_credential()
    route = respx.get(f"{BASE}/v1/account/services").mock(
        return_value=httpx.Response(200, json={"plan": "pro"})
    )
    main(["account"])
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-stored"


ANALYSIS_ACK = {"task_id": "va1", "status": "processing"}
ANALYSIS_BODY = {
    "task_id": "va1",
    "type": "video_analysis",
    "status": "succeeded",
    "variants_num": 2,
    "segments": [
        {"start": 0, "end": 12, "label": "intro", "prompt": "sparse piano"},
    ],
    "variations": [
        {"prompt": "cinematic strings, 90bpm"},
        {"prompt": "lo-fi hip hop, warm keys"},
    ],
    "duration_seconds": 30.0,
    "cost": 0.24,
}


ANALYSIS_BOTH_BODY = {
    **ANALYSIS_BODY,
    "mode": "both",
    "sfx_segments": [
        {"start": 0, "end": 4, "label": "none", "prompt": "wind, distant traffic"},
    ],
    "sfx_prompt": "naturalistic exterior ambience",
}


def _mock_analysis(body=ANALYSIS_BODY):
    respx.post(f"{BASE}/v1/video-analysis").mock(
        return_value=httpx.Response(202, json=ANALYSIS_ACK)
    )
    respx.get(f"{BASE}/v1/tasks/va1").mock(
        return_value=httpx.Response(200, json=body)
    )


@respx.mock
def test_video_analysis_prints_the_brief_as_json(capsys):
    """The result is a brief, not a file: it goes to stdout so it can be
    piped, and nothing is written to disk unless --output says so."""
    _mock_analysis()
    run(["video-analysis", "--video-url", "https://x/v.mp4"])
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "va1"
    assert out["segments"] == [
        {"start": 0, "end": 12, "label": "intro", "prompt": "sparse piano"}
    ]
    assert [v["prompt"] for v in out["variations"]] == [
        "cinematic strings, 90bpm",
        "lo-fi hip hop, warm keys",
    ]


@respx.mock
def test_video_analysis_sends_prompt_and_variants():
    _mock_analysis()
    route = respx.routes[0]
    run([
        "video-analysis",
        "--video-url", "https://x/v.mp4",
        "--prompt", "focus on the chase",
        "--variants", "2",
    ])
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "prompt=focus on the chase" in body
    assert "variants_num=2" in body


@respx.mock
def test_video_analysis_omits_unset_optionals():
    _mock_analysis()
    route = respx.routes[0]
    run(["video-analysis", "--video-url", "https://x/v.mp4"])
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "prompt" not in body
    assert "variants_num" not in body
    assert "mode" not in body


@respx.mock
def test_video_analysis_sends_mode():
    _mock_analysis()
    route = respx.routes[0]
    run(["video-analysis", "--video-url", "https://x/v.mp4", "--mode", "sfx"])
    body = unquote_plus(route.calls.last.request.content.decode())
    assert "mode=sfx" in body


def test_video_analysis_rejects_an_unknown_mode(capsys):
    """argparse owns the choice list, so a typo fails before any request
    (the CLI maps argparse errors to exit 1, like every other usage error)."""
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "video-analysis", "--video-url",
              "https://x/v.mp4", "--mode", "ambience"])
    assert exc.value.code == 1
    assert "invalid choice" in capsys.readouterr().err


@respx.mock
def test_video_analysis_prints_the_sound_design_brief_in_both_mode(capsys):
    """A `both` brief carries mode, sfx_segments and sfx_prompt in the wire
    shape, in a readable key order."""
    _mock_analysis(ANALYSIS_BOTH_BODY)
    run(["video-analysis", "--video-url", "https://x/v.mp4"])
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "both"
    assert out["sfx_segments"] == [
        {"start": 0, "end": 4, "label": "none", "prompt": "wind, distant traffic"}
    ]
    assert out["sfx_prompt"] == "naturalistic exterior ambience"
    assert list(out)[:6] == [
        "task_id", "status", "mode", "segments", "variations", "sfx_segments"
    ]
    assert list(out)[6] == "sfx_prompt"


@respx.mock
def test_video_analysis_omits_sound_design_keys_when_absent(capsys):
    """A music/sfx brief (and a pre-`mode` body) keeps the old shape: no
    mode, sfx_segments or sfx_prompt key at all, not empty placeholders."""
    _mock_analysis()
    run(["video-analysis", "--video-url", "https://x/v.mp4"])
    out = json.loads(capsys.readouterr().out)
    assert "mode" not in out
    assert "sfx_segments" not in out
    assert "sfx_prompt" not in out


@respx.mock
def test_video_analysis_music_mode_echo_only(capsys):
    _mock_analysis({**ANALYSIS_BODY, "mode": "music"})
    run(["video-analysis", "--video-url", "https://x/v.mp4", "--mode", "music"])
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "music"
    assert "sfx_segments" not in out
    assert "sfx_prompt" not in out


@respx.mock
def test_video_analysis_output_writes_the_brief_to_a_file(tmp_path, capsys):
    _mock_analysis()
    out = tmp_path / "brief.json"
    run(["video-analysis", "--video-url", "https://x/v.mp4", "--output", str(out)])
    written = json.loads(out.read_text())
    assert written["variations"][0]["prompt"] == "cinematic strings, 90bpm"
    # With --output the brief goes to the file, not to stdout.
    assert "Wrote" in capsys.readouterr().out


def test_video_analysis_requires_a_video_source(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--api-key", "sk-test", "video-analysis"])
    assert exc.value.code == 1
    # Asserted on the message, not just the exit code: an unknown command
    # also exits 1, so the code alone would pass before the command exists.
    assert "--video" in capsys.readouterr().err


# ---------- --stems (music stem separation) ----------


def _stems_entry(i, base="https://r2.example.com"):
    return {
        "stream_index": i,
        "drums": {"url": f"{base}/s{i}.drums.m4a"},
        "bass": {"url": f"{base}/s{i}.bass.m4a"},
        "vocals": {"url": f"{base}/s{i}.vocals.m4a"},
        "other": {"url": f"{base}/s{i}.other.m4a"},
    }


def _mock_stem_downloads(*indices):
    for i in indices:
        for stem in ("drums", "bass", "vocals", "other"):
            respx.get(f"https://r2.example.com/s{i}.{stem}.m4a").mock(
                return_value=httpx.Response(200, content=f"{stem}{i}".encode())
            )


@respx.mock
def test_text_to_music_stems_forces_async_and_saves_stem_files(tmp_path, capsys):
    submit = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, json={"task_id": "ts1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/ts1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "ts1", "type": "text_to_music", "status": "succeeded",
            "audio": [{"stream_index": 0, "url": "https://r2.example.com/ts1.m4a"}],
            "stems": [_stems_entry(0)],
        })
    )
    respx.get("https://r2.example.com/ts1.m4a").mock(
        return_value=httpx.Response(200, content=b"MIX")
    )
    _mock_stem_downloads(0)
    out = tmp_path / "take.m4a"
    run(["text-to-music", "--prompt", "lofi", "--duration", "10",
         "--stems", "--output", str(out)])
    # --stems must force the async submit-and-poll path, same as --format wav.
    assert submit.called
    body = submit.calls.last.request.content.decode()
    assert "stems=true" in body
    assert out.read_bytes() == b"MIX"
    for stem in ("drums", "bass", "vocals", "other"):
        assert (tmp_path / f"take.{stem}.m4a").read_bytes() == f"{stem}0".encode()
    # A clean separation warns about nothing.
    assert capsys.readouterr().err == ""


@respx.mock
def test_text_to_music_omits_stems_when_flag_unset(tmp_path):
    # Async for another reason (--format wav): the field must stay off the
    # wire entirely rather than pinning an explicit false.
    submit = respx.post(f"{BASE}/v1/text-to-music").mock(
        return_value=httpx.Response(200, json={"task_id": "tn1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/tn1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "tn1", "type": "text_to_music", "status": "succeeded",
            "audio": [{"stream_index": 0, "url": "https://r2.example.com/tn1.wav"}],
        })
    )
    respx.get("https://r2.example.com/tn1.wav").mock(
        return_value=httpx.Response(200, content=b"RIF")
    )
    run(["text-to-music", "--prompt", "lofi", "--duration", "10",
         "--format", "wav", "--output", str(tmp_path / "t.wav")])
    assert b"stems" not in submit.calls.last.request.content


@respx.mock
def test_video_to_music_stems_partial_failure_warns_but_saves_the_rest(tmp_path, capsys):
    """stems_error accompanies a PARTIAL stems list: the warning goes to
    stderr, the stems that DID come back are still written (named by their
    own stream_index, not list position), and the run is not an error —
    the music itself succeeded and separation is free."""
    submit = respx.post(f"{BASE}/v1/video-to-music").mock(
        return_value=httpx.Response(200, json={"task_id": "vs1", "status": "processing"})
    )
    respx.get(f"{BASE}/v1/tasks/vs1").mock(
        return_value=httpx.Response(200, json={
            "task_id": "vs1", "type": "video_to_music", "status": "succeeded",
            "variants_num": 2,
            "audio": [
                {"stream_index": 0, "url": "https://r2.example.com/vs1.0.m4a"},
                {"stream_index": 1, "url": "https://r2.example.com/vs1.1.m4a"},
            ],
            # Only stream 1 separated; positional lookup would misfile these.
            "stems": [_stems_entry(1)],
            "stems_error": "stream 0 failed to separate",
        })
    )
    respx.get("https://r2.example.com/vs1.0.m4a").mock(
        return_value=httpx.Response(200, content=b"A0")
    )
    respx.get("https://r2.example.com/vs1.1.m4a").mock(
        return_value=httpx.Response(200, content=b"A1")
    )
    _mock_stem_downloads(1)
    out = tmp_path / "take.m4a"
    run(["video-to-music", "--video-url", "http://x/y.mp4",
         "--variants", "2", "--stems", "--output", str(out)])
    assert "stems=true" in submit.calls.last.request.content.decode()
    assert (tmp_path / "take.0.m4a").read_bytes() == b"A0"
    assert (tmp_path / "take.1.m4a").read_bytes() == b"A1"
    # Stem files carry stream 1's index; stream 0 has none.
    assert (tmp_path / "take.1.drums.m4a").read_bytes() == b"drums1"
    assert (tmp_path / "take.1.other.m4a").read_bytes() == b"other1"
    assert not (tmp_path / "take.0.drums.m4a").exists()
    err = capsys.readouterr().err
    assert "stream 0 failed to separate" in err


def test_stems_passes_the_long_timeout_and_tri_state(tmp_path, monkeypatch):
    """--stems switches the wait to STEMS_WAIT_TIMEOUT — the SDK's 2700s
    default would abandon a separation that legitimately runs up to 30
    minutes past generation — while a stems-less async run keeps the
    default and sends no stems field at all."""
    from sonilo.resources.text_to_music import TextToMusic
    from sonilo.types import MusicAudioMedia, MusicResult

    calls = []

    def fake_generate_async(self, **kwargs):
        calls.append(kwargs)
        return MusicResult(
            task_id="t", status="succeeded",
            audio=[MusicAudioMedia(stream_index=0, url="https://r2.example.com/t.m4a")],
            stems=kwargs.get("stems") and [],
            stems_error="separation skipped" if kwargs.get("stems") else None,
        )

    monkeypatch.setattr(TextToMusic, "generate_async", fake_generate_async)
    with respx.mock:
        respx.get("https://r2.example.com/t.m4a").mock(
            return_value=httpx.Response(200, content=b"A")
        )
        run(["text-to-music", "--prompt", "x", "--duration", "10",
             "--stems", "--output", str(tmp_path / "a.m4a")])
        run(["text-to-music", "--prompt", "x", "--duration", "10",
             "--format", "wav", "--output", str(tmp_path / "b.wav")])
    assert calls[0]["stems"] is True
    assert calls[0]["timeout"] == 4500.0
    assert calls[1]["stems"] is None
    assert calls[1]["timeout"] == 2700.0


def test_stems_warns_when_none_come_back(tmp_path, monkeypatch, capsys):
    from sonilo.resources.text_to_music import TextToMusic
    from sonilo.types import MusicAudioMedia, MusicResult

    def fake_generate_async(self, **kwargs):
        return MusicResult(
            task_id="t", status="succeeded",
            audio=[MusicAudioMedia(stream_index=0, url="https://r2.example.com/t.m4a")],
        )

    monkeypatch.setattr(TextToMusic, "generate_async", fake_generate_async)
    with respx.mock:
        respx.get("https://r2.example.com/t.m4a").mock(
            return_value=httpx.Response(200, content=b"A")
        )
        run(["text-to-music", "--prompt", "x", "--duration", "10",
             "--stems", "--output", str(tmp_path / "a.m4a")])
    # The main output was written and the absence of stems is a warning,
    # never a failure exit.
    assert (tmp_path / "a.m4a").read_bytes() == b"A"
    assert "no stems" in capsys.readouterr().err
