"""Tests for CorrectedSTTEntity."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.stt_corrector.stt import CorrectedSTTEntity


def _make_config_entry(entry_id="test_entry", options=None):
    """Create a mock config entry."""
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.title = "Corrected STT"
    entry.data = {"wrapped_entity_id": "mock_registry_id"}
    entry.options = options or {}
    entry.runtime_data = MagicMock()
    entry.runtime_data.sensors = []
    return entry


def _make_wrapped_entity(
    text="hello world",
    result_state="success",
    supported_languages=None,
):
    """Create a mock wrapped STT entity."""
    wrapped = MagicMock()
    wrapped.supported_languages = supported_languages or ["en-US", "zh-TW"]
    wrapped.supported_formats = ["wav"]
    wrapped.supported_codecs = ["pcm"]
    wrapped.supported_bit_rates = [16]
    wrapped.supported_sample_rates = [16000]
    wrapped.supported_channels = [1]

    result = MagicMock()
    result.result = result_state
    result.text = text
    wrapped.async_process_audio_stream = AsyncMock(return_value=result)
    return wrapped


async def _audio_stream(chunks=None):
    """Create a test audio stream."""
    for chunk in chunks or [b"audio_data"]:
        yield chunk


class TestCorrectedSTTEntityProxy:
    @pytest.mark.asyncio
    async def test_forwards_audio_to_wrapped_entity(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="hello")
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            metadata = MagicMock(language="en-US")
            result = await entity.async_process_audio_stream(metadata, _audio_stream())

        wrapped.async_process_audio_stream.assert_called_once()
        assert result.text is not None

    @pytest.mark.asyncio
    async def test_returns_error_when_wrapped_unavailable(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=None):
            metadata = MagicMock(language="en-US")
            result = await entity.async_process_audio_stream(metadata, _audio_stream())

        assert result.result == "error"

    @pytest.mark.asyncio
    async def test_applies_correction_on_success(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="hello")
        entity = CorrectedSTTEntity(mock_hass, entry)

        mock_correction = MagicMock()
        mock_correction.corrected = "hello corrected"
        mock_correction.original = "hello"
        mock_correction.changes = []
        mock_correction.candidates = []
        mock_corrector = MagicMock()
        mock_corrector.correct.return_value = mock_correction
        entity._corrector = mock_corrector

        with (
            patch.object(entity, "_build_corrector", return_value=mock_corrector),
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=["phrase1"])
            metadata = MagicMock(language="en-US")
            result = await entity.async_process_audio_stream(metadata, _audio_stream())

        assert result.text == "hello corrected"

    @pytest.mark.asyncio
    async def test_passes_through_error_from_wrapped(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text=None, result_state="error")
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            metadata = MagicMock(language="en-US")
            result = await entity.async_process_audio_stream(metadata, _audio_stream())

        assert result.result == "error"

    @pytest.mark.asyncio
    async def test_forwards_every_chunk_in_order(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="ok")
        entity = CorrectedSTTEntity(mock_hass, entry)

        chunks = [b"chunk1", b"chunk2", b"chunk3"]
        captured_chunks = []

        async def capture_stream(metadata, stream):
            async for chunk in stream:
                captured_chunks.append(chunk)
            result = MagicMock()
            result.result = "success"
            result.text = "ok"
            return result

        wrapped.async_process_audio_stream = capture_stream

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="ok", original="ok", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, _audio_stream(chunks))

        assert captured_chunks == chunks

    @pytest.mark.asyncio
    async def test_relays_audio_lazily(self, mock_hass):
        """The wrapped entity must see chunks as they are produced.

        Draining the source first would hand a streaming-capable engine a
        burst with no live speech to overlap its chunked inference against.
        """
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="ok")
        entity = CorrectedSTTEntity(mock_hass, entry)

        events: list[str] = []

        async def source():
            for i in range(3):
                events.append(f"produce{i}")
                yield f"chunk{i}".encode()

        async def consume(metadata, stream):
            async for chunk in stream:
                events.append(f"consume{chunk.decode()[-1]}")
            result = MagicMock()
            result.result = "success"
            result.text = "ok"
            return result

        wrapped.async_process_audio_stream = consume

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="ok", original="ok", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, source())

        # Interleaved, not "produce every chunk, then consume every chunk".
        assert events == [
            "produce0",
            "consume0",
            "produce1",
            "consume1",
            "produce2",
            "consume2",
        ]

    @pytest.mark.asyncio
    async def test_processing_time_excludes_speech_when_engine_stops_early(
        self, mock_hass
    ):
        """An engine that finds the end of speech itself stops reading the stream.

        The stream then never ends, so the time must run from the last chunk
        the engine read, not from the start of the utterance.
        """
        sensor = MagicMock()
        entry = _make_config_entry()
        entry.runtime_data.sensors = [sensor]
        wrapped = _make_wrapped_entity(text="ok")
        entity = CorrectedSTTEntity(mock_hass, entry)
        clock = [0.0]

        async def speech():
            while True:
                yield b"chunk"
                clock[0] += 1.5  # the speaker keeps talking

        async def engine(metadata, stream):
            read = 0
            async for _ in stream:
                read += 1
                if read == 3:
                    break  # end of speech found 3 s into the utterance
            clock[0] += 0.1  # inference
            result = MagicMock()
            result.result = "success"
            result.text = "ok"
            return result

        wrapped.async_process_audio_stream = engine
        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="ok", original="ok", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
            patch(
                "custom_components.stt_corrector.stt.time.monotonic",
                side_effect=lambda: clock[0],
            ),
        ):
            mock_pb.build = AsyncMock(return_value=[])
            clock[0] = 0.0
            await entity.async_process_audio_stream(
                MagicMock(language="en-US"), speech()
            )

        stats = sensor.handle_transcription.call_args[0][0]
        assert stats.processing_time_ms == pytest.approx(100)

    @pytest.mark.asyncio
    async def test_pushes_stats_to_sensors(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="hello")
        sensor = MagicMock()
        entry.runtime_data.sensors = [sensor]
        entity = CorrectedSTTEntity(mock_hass, entry)

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="hello", original="hello", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, _audio_stream())

        sensor.handle_transcription.assert_called_once()
        stats = sensor.handle_transcription.call_args[0][0]
        assert stats.result_state == "success"

    @pytest.mark.asyncio
    async def test_production_uses_correct_not_diagnose(self, mock_hass):
        """Production uses correct(); diagnose() (which re-runs the fuzzy scan only for DEBUG
        candidate logging) is skipped when DEBUG is off."""
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="hello")
        entity = CorrectedSTTEntity(mock_hass, entry)

        mock_corrector = MagicMock()
        mock_corrector.correct.return_value = MagicMock(
            corrected="hi", original="hello", changes=[], candidates=[]
        )
        entity._corrector = mock_corrector

        with (
            patch.object(entity, "_build_corrector", return_value=mock_corrector),
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, _audio_stream())

        mock_corrector.correct.assert_called_once_with("hello")
        mock_corrector.diagnose.assert_not_called()


class TestCorrectedSTTEntityProperties:
    def test_proxies_supported_languages(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["en-US", "zh-TW"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages
        assert langs == ["en-US", "zh-TW"]

    def test_returns_empty_when_wrapped_unavailable(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=None):
            langs = entity.supported_languages
        assert langs == []

    @pytest.mark.asyncio
    async def test_correction_locale_follows_audio_and_is_logged(
        self, mock_hass, caplog
    ):
        """None until the first audio; the rebuild logs locale and matchers."""
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="你好", supported_languages=["zh"])
        entity = CorrectedSTTEntity(mock_hass, entry)
        assert entity.correction_locale is None

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
            caplog.at_level(logging.DEBUG, logger="custom_components.stt_corrector"),
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="zh-TW")
            metadata.format = "wav"
            metadata.codec = "pcm"
            metadata.bit_rate = 16
            metadata.sample_rate = 16000
            metadata.channel = 1
            await entity.async_process_audio_stream(metadata, _audio_stream())

        assert entity.correction_locale == "zh-TW"
        assert "corrector for locale zh-TW" in caplog.text
        assert "PinyinMatcher(taiwan_readings)" in caplog.text

    @pytest.mark.asyncio
    async def test_test_correction_language_corrects_as_that_locale(self, mock_hass):
        """With language, a test matches live speech without changing the live corrector."""
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        live = entity._corrector

        with patch.object(entity, "_phrase_builder") as mock_pb:
            mock_pb.build = AsyncMock(return_value=["垃圾"])
            unknown = await entity.async_test_correction("今天要到樂瑟")
            zh_tw = await entity.async_test_correction("今天要到樂瑟", "zh-TW")

        assert unknown.corrected == "今天要到樂瑟"
        assert zh_tw.corrected == "今天要到垃圾"
        assert entity._corrector is live
        assert entity.correction_locale is None

    @pytest.mark.asyncio
    async def test_records_recognitions_and_plans_fixes_against_them(self, mock_hass):
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(text="打開力戰", supported_languages=["zh"])
        entity = CorrectedSTTEntity(mock_hass, entry)
        mock_hass.async_add_executor_job = AsyncMock(
            side_effect=lambda func, *args: func(*args)
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=["立扇"])
            metadata = MagicMock(language="zh-TW")
            metadata.format = "wav"
            metadata.codec = "pcm"
            metadata.bit_rate = 16
            metadata.sample_rate = 16000
            metadata.channel = 1
            await entity.async_process_audio_stream(metadata, _audio_stream())
            plan = await entity.async_plan_mishearing_fix(
                "打開力戰", "打開立扇", "zh-TW"
            )

        assert entity.recognitions.find("打開力戰").locale == "zh-TW"
        assert plan.status == "fix"
        assert (plan.fix.kind, plan.fix.wrong, plan.fix.right) == (
            "replacement",
            "力戰",
            "立扇",
        )


class TestCorrectedSTTEntityLifecycle:
    @pytest.mark.asyncio
    async def test_registers_in_runtime_data(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        await entity.async_added_to_hass()
        assert entry.runtime_data.entity is entity

    @pytest.mark.asyncio
    async def test_starts_phrase_builder_listening(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        entity._phrase_builder = MagicMock()
        await entity.async_added_to_hass()
        entity._phrase_builder.async_start_listening.assert_called_once()

    @pytest.mark.asyncio
    async def test_stops_phrase_builder_on_remove(self, mock_hass):
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        entity._phrase_builder = MagicMock()
        await entity.async_will_remove_from_hass()
        entity._phrase_builder.async_stop_listening.assert_called_once()

    @pytest.mark.asyncio
    async def test_entity_id_change_keeps_entity_wired(self, mock_hass):
        """Renaming the corrector keeps it registered and tracking its source."""
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)
        entity._phrase_builder = MagicMock()
        unsub = MagicMock()
        with patch(
            "homeassistant.helpers.event.async_track_entity_registry_updated_event",
            return_value=unsub,
        ):
            await entity.async_added_to_hass()

        entity.entity_id = "stt.renamed_corrector"
        entity.async_entity_id_changed("stt.corrected_stt")

        assert entry.runtime_data.entity is entity
        unsub.assert_not_called()
        entity._phrase_builder.async_stop_listening.assert_not_called()


class TestSupportedLanguagesMerge:
    """Test supported_languages includes mapped locales from language config."""

    def test_adds_mapped_locale_not_in_native_list(self, mock_hass):
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh"},
                    }
                }
            }
        )
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["zh", "en-US"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert "zh-TW" in langs
        assert "zh" in langs
        assert "en-US" in langs

    def test_no_duplicate_when_native_supports_locale(self, mock_hass):
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh-TW"},
                    }
                }
            }
        )
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["zh-TW", "en-US"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert langs.count("zh-TW") == 1

    def test_empty_stt_language_not_added(self, mock_hass):
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-cn": {"stt_language": ""},
                    }
                }
            }
        )
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["zh"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert "zh-CN" not in langs
        assert "zh-cn" not in langs

    def test_no_language_config_auto_computes_defaults(self, mock_hass):
        """Without stored config, auto-compute defaults via prefix matching."""
        entry = _make_config_entry(options={})
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["en-US", "zh"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        # zh prefix-matches zh-TW, zh-HK, zh-CN from MandarinModule
        assert "en-US" in langs
        assert "zh" in langs
        assert "zh-TW" in langs
        assert "zh-HK" in langs
        assert "zh-CN" in langs

    def test_no_prefix_match_no_auto_add(self, mock_hass):
        """When underlying STT has no matching language, locales are not added."""
        entry = _make_config_entry(options={})
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["en-US", "ja-JP"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert langs == ["en-US", "ja-JP"]
        assert "zh-TW" not in langs

    def test_multiple_locales_mapped(self, mock_hass):
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh"},
                        "zh-hk": {"stt_language": "zh"},
                        "zh-cn": {"stt_language": ""},
                    }
                }
            }
        )
        entity = CorrectedSTTEntity(mock_hass, entry)
        wrapped = _make_wrapped_entity(supported_languages=["zh"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert "zh" in langs
        assert "zh-TW" in langs
        assert "zh-HK" in langs
        assert "zh-CN" not in langs

    def test_wrapped_unavailable_returns_empty(self, mock_hass):
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh"},
                    }
                }
            }
        )
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=None):
            langs = entity.supported_languages

        assert langs == []


class TestLanguageRemapping:
    """Test language remapping in async_process_audio_stream."""

    @pytest.mark.asyncio
    async def test_remaps_language_to_underlying_stt(self, mock_hass):
        """When locale has stt_language mapping, forward mapped language to wrapped entity."""
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh", "script_conversion": "s2tw"},
                    }
                }
            }
        )
        wrapped = _make_wrapped_entity(text="你好", supported_languages=["zh"])
        entity = CorrectedSTTEntity(mock_hass, entry)

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="你好", original="你好", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="zh-TW")
            metadata.format = "wav"
            metadata.codec = "pcm"
            metadata.bit_rate = 16
            metadata.sample_rate = 16000
            metadata.channel = 1
            await entity.async_process_audio_stream(metadata, _audio_stream())

        # Verify the wrapped entity received "zh" not "zh-TW"
        call_args = wrapped.async_process_audio_stream.call_args
        forwarded_metadata = call_args[0][0]
        assert forwarded_metadata.language == "zh"

    @pytest.mark.asyncio
    async def test_no_remap_when_no_mapping(self, mock_hass):
        """When locale has no stt_language mapping, forward original language."""
        entry = _make_config_entry(options={})
        wrapped = _make_wrapped_entity(text="hello", supported_languages=["en-US"])
        entity = CorrectedSTTEntity(mock_hass, entry)

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="hello", original="hello", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, _audio_stream())

        call_args = wrapped.async_process_audio_stream.call_args
        forwarded_metadata = call_args[0][0]
        assert forwarded_metadata.language == "en-US"

    @pytest.mark.asyncio
    async def test_corrector_uses_original_locale(self, mock_hass):
        """Correction pipeline sees the original locale, not the remapped one."""
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh", "script_conversion": "s2tw"},
                    }
                }
            }
        )
        wrapped = _make_wrapped_entity(text="你好", supported_languages=["zh"])
        entity = CorrectedSTTEntity(mock_hass, entry)

        build_locale = None

        def capture_build_corrector(locale=None, cfg=None):
            nonlocal build_locale
            build_locale = locale
            corrector = MagicMock()
            corrector.correct.return_value = MagicMock(
                corrected="你好", original="你好", changes=[], candidates=[]
            )
            return corrector

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(
                entity, "_build_corrector", side_effect=capture_build_corrector
            ),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="zh-TW")
            metadata.format = "wav"
            metadata.codec = "pcm"
            metadata.bit_rate = 16
            metadata.sample_rate = 16000
            metadata.channel = 1
            await entity.async_process_audio_stream(metadata, _audio_stream())

        # Corrector is built with original locale "zh-TW", not remapped "zh"
        assert build_locale == "zh-TW"

    @pytest.mark.asyncio
    async def test_natively_supported_locale_not_remapped(self, mock_hass):
        """When locale is natively supported, stt_language mapping to itself doesn't remap."""
        entry = _make_config_entry(
            options={
                "language_config": {
                    "mandarin": {
                        "zh-tw": {"stt_language": "zh-TW"},
                    }
                }
            }
        )
        wrapped = _make_wrapped_entity(text="你好", supported_languages=["zh-TW"])
        entity = CorrectedSTTEntity(mock_hass, entry)

        entity._corrector = MagicMock()
        entity._corrector.correct.return_value = MagicMock(
            corrected="你好", original="你好", changes=[], candidates=[]
        )

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            metadata = MagicMock(language="zh-TW")
            metadata.format = "wav"
            metadata.codec = "pcm"
            metadata.bit_rate = 16
            metadata.sample_rate = 16000
            metadata.channel = 1
            await entity.async_process_audio_stream(metadata, _audio_stream())

        call_args = wrapped.async_process_audio_stream.call_args
        forwarded_metadata = call_args[0][0]
        assert forwarded_metadata.language == "zh-TW"


class TestAudioProcessing:
    """The pipeline and satellites read audio preferences from the corrector."""

    def test_reports_the_wrapped_entity_preferences(self, mock_hass):
        """Preferences such as raw audio (no gain, no noise reduction) pass through."""
        wrapped = _make_wrapped_entity(supported_languages=["de-DE"])
        raw_audio = MagicMock(name="raw_audio_processing")
        wrapped.async_get_audio_processing.return_value = raw_audio
        entity = CorrectedSTTEntity(mock_hass, _make_config_entry())

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            result = entity.async_get_audio_processing(MagicMock(language="de-DE"))

        assert result is raw_audio

    def test_asks_the_wrapped_entity_in_the_language_it_will_receive(self, mock_hass):
        """An engine choosing preferences by language must see the mapped one."""
        entry = _make_config_entry(
            options={"language_config": {"mandarin": {"zh-tw": {"stt_language": "zh"}}}}
        )
        wrapped = _make_wrapped_entity(supported_languages=["zh"])
        entity = CorrectedSTTEntity(mock_hass, entry)

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            entity.async_get_audio_processing(MagicMock(language="zh-TW"))

        asked = wrapped.async_get_audio_processing.call_args[0][0]
        assert asked.language == "zh"

    def test_falls_back_to_defaults_when_wrapped_unavailable(self, mock_hass):
        from homeassistant.components.stt import DEFAULT_AUDIO_PROCESSING

        entity = CorrectedSTTEntity(mock_hass, _make_config_entry())

        with patch.object(entity, "_get_wrapped_entity", return_value=None):
            result = entity.async_get_audio_processing(MagicMock(language="en-US"))

        assert result is DEFAULT_AUDIO_PROCESSING


class TestCaptureDeviceRelay:
    """Chain-head introspection + ContextVar relay (capture.py)."""

    @staticmethod
    def _pipeline_run_stream(satellite_id="assist_satellite.kitchen"):
        """A stream shaped like assist_pipeline's processor generator."""

        class PipelineRun:
            def __init__(self):
                self._device_id = None
                self._satellite_id = satellite_id

        class _DefaultPipelineProcessor:
            def __init__(self, host):
                self.host = host

            async def _speech_to_text_stream(self):
                yield b"audio_data"

        return _DefaultPipelineProcessor(PipelineRun())._speech_to_text_stream()

    @pytest.mark.asyncio
    async def test_relays_capture_device_during_wrapped_call(self, mock_hass):
        from custom_components.stt_corrector.capture import capture_context_var

        mock_hass.data = {}
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)

        seen: list[str | None] = []

        async def wrapped_call(metadata, stream):
            async for _ in stream:
                pass
            seen.append(capture_context_var(mock_hass).get())
            result = MagicMock()
            result.result = "error"
            result.text = None
            return result

        wrapped = _make_wrapped_entity()
        wrapped.async_process_audio_stream = AsyncMock(side_effect=wrapped_call)

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(
                metadata, self._pipeline_run_stream()
            )

        # Visible to the wrapped entity during the call…
        assert seen == ["assist_satellite.kitchen"]
        # …and reset afterwards (no leak into later invocations).
        assert capture_context_var(mock_hass).get() is None

    @pytest.mark.asyncio
    async def test_stats_carry_capture_device(self, mock_hass):
        mock_hass.data = {}
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)

        pushed: list = []
        with (
            patch.object(entity, "_get_wrapped_entity", return_value=None),
            patch.object(entity, "_push_stats", side_effect=pushed.append),
        ):
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(
                metadata, self._pipeline_run_stream()
            )

        assert pushed[0].capture_device == "assist_satellite.kitchen"

    @pytest.mark.asyncio
    async def test_plain_stream_relays_none(self, mock_hass):
        mock_hass.data = {}
        entry = _make_config_entry()
        entity = CorrectedSTTEntity(mock_hass, entry)

        pushed: list = []
        with (
            patch.object(entity, "_get_wrapped_entity", return_value=None),
            patch.object(entity, "_push_stats", side_effect=pushed.append),
        ):
            metadata = MagicMock(language="en-US")
            await entity.async_process_audio_stream(metadata, _audio_stream())

        assert pushed[0].capture_device is None


class TestScriptTagLocales:
    """A pipeline may send zh-Hant / zh rather than a region tag."""

    @staticmethod
    def _metadata(language: str) -> MagicMock:
        metadata = MagicMock(language=language)
        metadata.format = "wav"
        metadata.codec = "pcm"
        metadata.bit_rate = 16
        metadata.sample_rate = 16000
        metadata.channel = 1
        return metadata

    @pytest.mark.asyncio
    async def test_script_tag_reaches_region_only_stt_and_corrects_as_taiwan(
        self, mock_hass
    ):
        """zh-Hant must reach a zh-TW-only engine as zh-TW, corrected as zh-TW."""
        entry = _make_config_entry()
        wrapped = _make_wrapped_entity(
            text="今天要到樂瑟", supported_languages=["zh-TW"]
        )
        entity = CorrectedSTTEntity(mock_hass, entry)

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=["垃圾"])
            result = await entity.async_process_audio_stream(
                self._metadata("zh-Hant"), _audio_stream()
            )

        forwarded = wrapped.async_process_audio_stream.call_args[0][0]
        assert forwarded.language == "zh-TW"
        assert entity.correction_locale == "zh-TW"
        assert entity.recognitions.find("今天要到樂瑟").locale == "zh-TW"
        assert result.text == "今天要到垃圾"

    @pytest.mark.asyncio
    async def test_bare_zh_follows_ha_country(self, mock_hass):
        """With HA set to Taiwan, a bare zh test corrects with Taiwan readings."""
        mock_hass.config.country = "TW"
        entity = CorrectedSTTEntity(mock_hass, _make_config_entry())

        with patch.object(entity, "_phrase_builder") as mock_pb:
            mock_pb.build = AsyncMock(return_value=["垃圾"])
            result = await entity.async_test_correction("今天要到樂瑟", "zh")

        assert result.corrected == "今天要到垃圾"

    def test_script_only_stt_still_offers_region_locales(self, mock_hass):
        """A wrapped STT offering only zh-Hant/zh-Hans still exposes zh-TW."""
        entity = CorrectedSTTEntity(mock_hass, _make_config_entry())
        wrapped = _make_wrapped_entity(supported_languages=["zh-Hant", "zh-Hans"])

        with patch.object(entity, "_get_wrapped_entity", return_value=wrapped):
            langs = entity.supported_languages

        assert "zh-TW" in langs

    @pytest.mark.asyncio
    async def test_tag_the_stt_supports_is_forwarded_as_sent(self, mock_hass):
        """zh-Hant goes to an engine offering both zh-Hant and zh-TW unchanged."""
        wrapped = _make_wrapped_entity(
            text="你好", supported_languages=["zh-TW", "zh-Hant"]
        )
        entity = CorrectedSTTEntity(mock_hass, _make_config_entry())

        with (
            patch.object(entity, "_get_wrapped_entity", return_value=wrapped),
            patch.object(entity, "_phrase_builder") as mock_pb,
        ):
            mock_pb.build = AsyncMock(return_value=[])
            await entity.async_process_audio_stream(
                self._metadata("zh-Hant"), _audio_stream()
            )

        forwarded = wrapped.async_process_audio_stream.call_args[0][0]
        assert forwarded.language == "zh-Hant"
        assert entity.correction_locale == "zh-TW"
