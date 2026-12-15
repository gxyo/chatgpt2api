from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from services import openai_backend_api
from services.openai_backend_api import (
    ImageStreamWaitTimeout,
    OpenAIBackendAPI,
)


class AsyncCloseTests(unittest.TestCase):
    def test_close_response_async_does_not_block(self):
        closed = threading.Event()

        class SlowResponse:
            def close(self):
                time.sleep(0.3)
                closed.set()

        started = time.monotonic()
        openai_backend_api._close_response_async(SlowResponse())
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.1)
        self.assertTrue(closed.wait(1.0))

    def test_stream_cap_does_not_wait_for_blocking_response_close(self):
        backend = OpenAIBackendAPI(access_token="token-a")
        backend.conduit_window_held = True
        backend._bootstrap = lambda: None
        backend._get_chat_requirements = lambda: SimpleNamespace()
        backend._prepare_image_conversation = lambda *args, **kwargs: "conduit-token"
        closed = threading.Event()

        class SlowResponse:
            def close(self):
                time.sleep(0.5)
                closed.set()

        backend._start_image_generation = lambda *args, **kwargs: SlowResponse()
        backend._release_conduit_window = lambda reason="": None

        def fake_iter(response, on_line=None):
            yield ""
            time.sleep(0.01)
            if on_line:
                on_line()  # 触发 ImageStreamWaitTimeout
            yield ""

        started = time.monotonic()
        with mock.patch.object(openai_backend_api, "iter_sse_payloads", fake_iter):
            with self.assertRaises(ImageStreamWaitTimeout):
                list(backend._stream_picture_conversation(
                    "prompt", "gpt-image-2", [], stream_wait_secs=0.001,
                ))
        elapsed = time.monotonic() - started

        # close() 在后台阻塞 0.5s，但不能拖住主流程进入轮询。
        self.assertLess(elapsed, 0.2)
        self.assertTrue(closed.wait(1.5))


class ParallelUploadTests(unittest.TestCase):
    def test_reference_images_upload_in_parallel_and_keep_order(self):
        backend = OpenAIBackendAPI(access_token="")

        def slow_upload(image, name):
            time.sleep(0.2)
            return {"file_id": f"id-{name}", "file_name": name}

        class FakeUploader:
            def __init__(self, access_token="", deadline=None):
                self.trace_id = ""
                self.access_token = access_token

            def _upload_image(self, image, name):
                return slow_upload(image, name)

        started = time.monotonic()
        with mock.patch.object(backend, "_upload_image", slow_upload), \
                mock.patch.object(openai_backend_api, "OpenAIBackendAPI", FakeUploader):
            refs = backend._upload_reference_images(["a", "b", "c", "d"])
        elapsed = time.monotonic() - started

        self.assertEqual(
            [item["file_name"] for item in refs],
            ["image_1.png", "image_2.png", "image_3.png", "image_4.png"],
        )
        # 串行需要 0.8s，并行（4 线程）约 0.2s。
        self.assertLess(elapsed, 0.55)

    def test_upload_error_is_raised_in_input_order(self):
        backend = OpenAIBackendAPI(access_token="")

        class FakeUploader:
            def __init__(self, access_token="", deadline=None):
                self.trace_id = ""

            def _upload_image(self, image, name):
                raise RuntimeError(f"upload failed: {name}")

        with mock.patch.object(
                    backend, "_upload_image",
                    lambda image, name: {"file_name": name},
                ), mock.patch.object(openai_backend_api, "OpenAIBackendAPI", FakeUploader):
            with self.assertRaises(RuntimeError) as raised:
                backend._upload_reference_images(["a", "b"])

        self.assertIn("image_2.png", str(raised.exception))


class PollFetchGraceTests(unittest.TestCase):
    def test_poll_hit_extends_deadline_for_download(self):
        backend = OpenAIBackendAPI(access_token="", deadline=time.monotonic() + 10)
        backend._poll_image_results = lambda *args, **kwargs: (
            ["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],
            ["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],
        )
        backend._resolve_image_urls = lambda *args, **kwargs: ["http://img/1"]

        urls = backend.resolve_conversation_image_urls("conv-1", [], [], poll_timeout_secs=5)

        self.assertEqual(urls, ["http://img/1"])
        # 轮询拿到 id 后，deadline 被延到约 45s 后，足够解析地址和下载。
        self.assertGreater(backend.deadline, time.monotonic() + 40)


if __name__ == "__main__":
    unittest.main()
