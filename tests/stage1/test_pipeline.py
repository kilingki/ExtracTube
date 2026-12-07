"""Stage1 local regression suite; live YouTube/ASR/FA is opt-in in run_stage1.py."""
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from extractube import infer, pipeline
from extractube.settings import Settings


class Stage1Regression(unittest.TestCase):
    def test_existing_local_contracts(self):
        source = Path(__file__).with_name("run_stage1.py")
        tests = runpy.run_path(str(source))
        for name in ("test_alignment_validation", "test_sentences", "test_video_id", "test_cli_usage"):
            tests[name]()
        with tempfile.TemporaryDirectory(prefix="extractube-stage1-local-") as tmp:
            root = Path(tmp)
            tests["test_commit_crash"](root)
            tests["test_lock"](root)
            for name, folder in (("test_pipeline", "pipe"), ("test_redirect_and_body_limit", "http"), ("test_long_chunk", "long"), ("test_empty_transcript", "empty")):
                tests[name](root / folder)
        self.assertEqual(len(tests["CHECKS"]), 41)
        self.assertTrue(all(row["ok"] for row in tests["CHECKS"]))


    def test_asr_prompt_changes_only_asr_request_and_cache_settings(self):
        baseline = Settings()
        hinted = baseline.copy(asr_prompt="  공학 용어: Query, KV cache  ")
        self.assertEqual(pipeline._expected_settings("asr", baseline, "video"), {
            "infer_model_id": "qwen-asr",
            "form": {"response_format": "verbose_json", "include_chunks": "true", "language": "ko"},
        })
        self.assertEqual(
            pipeline._expected_settings("asr", hinted, "video")["form"]["prompt"],
            "공학 용어: Query, KV cache",
        )
        self.assertEqual(
            pipeline._expected_settings("fa", hinted, "video"),
            pipeline._expected_settings("fa", baseline, "video"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "source.wav"
            wav.write_bytes(b"test audio")
            for settings in (baseline, hinted):
                client = infer.HttpInferClient(settings)
                with patch.object(client, "_post") as post:
                    client.transcribe(wav)
                model, body, _ = post.call_args.args
                self.assertEqual(model, "qwen-asr")
                self.assertIn(b'name="language"\r\n\r\nko\r\n', body)
                if settings is baseline:
                    self.assertNotIn(b'name="prompt"', body)
                else:
                    self.assertIn(
                        'name="prompt"\r\n\r\n공학 용어: Query, KV cache\r\n'.encode(),
                        body,
                    )
