import io
import time
import unittest
from unittest.mock import Mock, patch

import app


class VoiceTranscriptionRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        self.user_patch = patch.object(
            app.users_store,
            "get_user_by_id",
            return_value={"id": "probe", "username": "probe", "role": "admin"},
        )
        self.user_patch.start()
        self.addCleanup(self.user_patch.stop)
        with self.client.session_transaction() as session:
            session.update(
                logged_in=True,
                user_id="probe",
                username="probe",
                role="admin",
                last_activity=time.time(),
                login_csrf_token="voice-test-csrf",
            )

    def test_manual_and_hands_free_route_uses_local_whisper(self):
        from llama_web.voice import stt as local_stt
        audio = io.BytesIO(b"sample audio")
        with patch.object(local_stt, "transcribe", return_value="hello llama_web") as whisper:
            response = self.client.post(
                "/api/voice/transcribe",
                data={"audio": (audio, "recording.webm")},
                headers={"X-CSRF-Token": "voice-test-csrf"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["text"], "hello llama_web")
        whisper.assert_called_once_with(b"sample audio", filename="recording.webm",
                                        language=None)

    def test_stt_language_can_be_configured_by_environment(self):
        from llama_web.voice import stt as local_stt
        with patch.dict("os.environ", {"LLAMA_WEB_STT_LANGUAGE": "hi"}), \
             patch.object(local_stt, "transcribe", return_value="नमस्ते") as whisper:
            response = self.client.post(
                "/api/voice/transcribe",
                data={"audio": (io.BytesIO(b"sample audio"), "recording.webm"),
                      "language": ""},
                headers={"X-CSRF-Token": "voice-test-csrf"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(whisper.call_args.kwargs.get("language"), "hi")

    def test_transcription_errors_return_actionable_backend_error(self):
        from llama_web.voice import stt as local_stt
        with patch.object(local_stt, "transcribe", side_effect=local_stt.VoiceError("Whisper unavailable")):
            response = self.client.post(
                "/api/voice/transcribe",
                data={"audio": (io.BytesIO(b"sample audio"), "recording.webm")},
                headers={"X-CSRF-Token": "voice-test-csrf"},
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("Whisper unavailable", response.json["error"])


class LocalSpeechModelTests(unittest.TestCase):
    def test_defaults_to_turbo_model_and_keeps_quiet_speech(self):
        from llama_web.voice import stt as local_stt
        model = Mock()
        info = Mock(language="en", language_probability=0.98, duration=6.0)
        model.transcribe.return_value = ([Mock(text=" Hello there.")], info)

        with patch.dict("os.environ", {}, clear=True), \
             patch.object(local_stt, "_get_model", return_value=model), \
             patch.object(local_stt, "_to_wav", return_value=b"wav"):
            text = local_stt.transcribe(b"audio")

        self.assertEqual(text, "Hello there.")
        self.assertEqual(local_stt._model_name(),
                         "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
        options = model.transcribe.call_args.kwargs
        self.assertEqual(options["vad_parameters"]["threshold"], 0.35)
        self.assertEqual(options["vad_parameters"]["speech_pad_ms"], 500)
        self.assertEqual(options["language_detection_segments"], 3)
        self.assertFalse(options["condition_on_previous_text"])


if __name__ == "__main__":
    unittest.main()
