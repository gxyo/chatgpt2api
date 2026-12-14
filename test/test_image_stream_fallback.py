from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from services.config import ConfigStore
from services.openai_backend_api import (
    ImagePollTimeoutError,
    ImageStreamWaitTimeout,
    InvalidAccessTokenError,
    OpenAIBackendAPI,
)
from services.protocol import conversation
from services.protocol.conversation import ConversationRequest
from utils.helper import UpstreamHTTPError


class FakeImageBackend:
    """只实现 stream_image_outputs 会用到的取图接口。"""

    def __init__(self, urls: list[str] | None = None):
        self.access_token = "token-a"
        self.account = {"email": "a@example.test"}
        self.deadline = time.monotonic() + 60
        self.trace_id = "trace-1"
        self.image_asset_seen = False
        self.image_stream_tail: list[dict] = []
        self.image_phases: dict[str, float] = {}
        self.image_resolve_diagnostics: dict = {}
        self.urls = urls if urls is not None else ["http://img/1"]
        self.poll_timeouts: list[float] = []
        self.downloaded: list[list[str]] = []

    def _query_backend_tasks(self, conversation_id="", timeout_secs=10.0):
        return []

    def resolve_conversation_image_urls(
            self, conversation_id, file_ids, sediment_ids,
            poll: bool = True, poll_timeout_secs=None,
    ):
        self.poll_timeouts.append(poll_timeout_secs)
        return list(self.urls)

    def download_image_bytes(self, urls):
        self.downloaded.append(list(urls))
        return [b"image-bytes"]


def _event(**overrides):
    event = {
        "type": "conversation.event",
        "text": "",
        "conversation_id": "conv-1",
        "file_ids": [],
        "sediment_ids": [],
        "blocked": False,
        "tool_invoked": True,
        "turn_use_case": "image gen",
        "raw": {},
    }
    event.update(overrides)
    return event


class ConversationStateTests(unittest.TestCase):
    def test_image_gen_estimated_duration_marks_tool_invoked(self):
        # 上游只发 image_gen_estimated_duration_ms、没有 server_ste_metadata 时，
        # 也要认成「图片工具已开始」，否则等图上限截断后会被误判成没起图而换号。
        state = conversation.ConversationState()
        payload = (
            '{"v": [{"p": "/message/metadata", "o": "append", '
            '"v": {"image_gen_estimated_duration_ms": 45000}}]}'
        )

        conversation.update_conversation_state(state, payload)

        self.assertIs(state.tool_invoked, True)

    def test_referenced_image_ids_are_not_captured_as_outputs(self):
        # 模型把工具参数当正文吐出来时，referenced_image_ids 是上传的参考图。
        # 它们不能被当成已生成的图片，否则会跳过等图上限、白给取图宽限，
        # 甚至把参考图当成品下载。
        ref_id = "file_00000000" + "a" * 24
        state = conversation.ConversationState()
        state.tool_invoked = True
        payload = (
            '{"v": "{\\"size\\":\\"1024x1536\\",\\"n\\":1,'
            '\\"referenced_image_ids\\":[\\"' + ref_id + '\\"],\\"prompt\\":null}"}'
        )

        conversation.update_conversation_state(state, payload, {"type": "conversation.delta"})

        self.assertEqual(state.file_ids, [])
        self.assertEqual(state.sediment_ids, [])

    def test_generated_asset_pointer_still_captured_next_to_references(self):
        out_id = "file_00000000" + "b" * 24
        ref_id = "file_00000000" + "a" * 24
        state = conversation.ConversationState()
        payload = (
            '{"v": {"message": {"author": {"role": "tool"}, '
            '"metadata": {"async_task_type": "image_gen"}, '
            '"content": {"content_type": "multimodal_text", "parts": ['
            '{"content_type": "image_asset_pointer", "asset_pointer": "file-service://' + out_id + '"}'
            ']}}}, "referenced_image_ids": ["' + ref_id + '"]}'
        )
        event = json.loads(payload)

        conversation.update_conversation_state(state, payload, event)

        self.assertEqual(state.file_ids, [out_id])


class RequestBudgetTests(unittest.TestCase):
    def test_heavy_requests_get_more_budget(self):
        with mock.patch.object(conversation, "config", SimpleNamespace(image_poll_timeout_secs=120)):
            self.assertEqual(conversation.image_request_budget_secs("1024x1024", 0), 120)
            # 4096² 单独 +45s。
            self.assertEqual(conversation.image_request_budget_secs("4096x4096", 0), 165)
            # 大尺寸 + 多参考图封顶 180s。
            self.assertEqual(conversation.image_request_budget_secs("4096x4096", 2), 180)
            self.assertEqual(conversation.image_request_budget_secs("4096x4096", 5), 180)
            # 多参考图对普通尺寸也放宽：5 张 -> +45s。
            self.assertEqual(conversation.image_request_budget_secs("1024x1024", 5), 165)
            # auto / 比例尺寸按基础预算。
            self.assertEqual(conversation.image_request_budget_secs("auto", 1), 120)
            self.assertEqual(conversation.image_request_budget_secs("3:4", 1), 120)

    def test_deadline_uses_request_shape_when_no_explicit_timeout(self):
        with mock.patch.object(conversation, "config", SimpleNamespace(image_poll_timeout_secs=120)):
            deadline = conversation.image_request_deadline(None, size="4096x4096", image_count=2)
        remaining = conversation.remaining_image_deadline_secs(deadline)
        self.assertGreater(remaining, 170)
        self.assertLessEqual(remaining, 180)

    def test_extract_image_estimated_duration_both_shapes(self):
        self.assertEqual(
            conversation.extract_image_estimated_duration_ms(
                '{"v": {"image_gen_estimated_duration_ms": 45000}}'
            ),
            45000,
        )
        self.assertEqual(
            conversation.extract_image_estimated_duration_ms(
                '{"v": [{"p": "/message/metadata/image_gen_estimated_duration_ms", '
                '"o": "replace", "v": 15651}]}'
            ),
            15651,
        )
        self.assertEqual(conversation.extract_image_estimated_duration_ms("no estimate here"), 0)


class StreamWaitConfigTests(unittest.TestCase):
    def test_defaults_and_clamping(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "config.json"
            path.write_text(json.dumps({"auth-key": "test-auth"}), encoding="utf-8")
            store = ConfigStore(path)

            self.assertEqual(store.image_stream_wait_secs, 40)
            self.assertEqual(store.image_retry_extension_secs, 30)

            # 等图上限不会超过请求总预算；续期上限 120s，0 表示关闭。
            store.update({"image_stream_wait_secs": 999, "image_retry_extension_secs": 999})
            self.assertEqual(store.image_stream_wait_secs, store.image_poll_timeout_secs)
            self.assertEqual(store.image_retry_extension_secs, 120)

            store.update({"image_retry_extension_secs": 0})
            self.assertEqual(store.image_retry_extension_secs, 0)

    def test_image_max_n_defaults_and_clamp(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "config.json"
            path.write_text(json.dumps({"auth-key": "test-auth"}), encoding="utf-8")
            store = ConfigStore(path)

            self.assertEqual(store.image_max_n, 4)
            store.update({"image_max_n": 99})
            self.assertEqual(store.image_max_n, 10)
            store.update({"image_max_n": 0})
            self.assertEqual(store.image_max_n, 1)
            store.update({"image_max_n": 6})
            self.assertEqual(store.image_max_n, 6)


class StreamWaitCapTests(unittest.TestCase):
    def test_stream_wait_timeout_falls_back_to_poll_instead_of_failing(self):
        backend = FakeImageBackend()
        seen_kwargs: dict = {}

        def fake_events(*args, **kwargs):
            seen_kwargs.update(kwargs)
            yield _event()
            raise ImageStreamWaitTimeout("image stream wait exceeded")

        request = ConversationRequest(
            model="gpt-image-2",
            prompt="draw a cat",
            images=["data:image/png;base64,AA=="],
            deadline=time.monotonic() + 120,
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            outputs = list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(outputs[-1].kind, "result")
        self.assertEqual(backend.downloaded, [["http://img/1"]])
        # 等图上限按设置传给了读流层。
        self.assertEqual(seen_kwargs.get("stream_wait_secs"), conversation.config.image_stream_wait_secs)
        # 截断后用的是剩余预算轮询，而不是 40s 冷轮询。
        self.assertEqual(len(backend.poll_timeouts), 1)
        self.assertGreater(backend.poll_timeouts[0], conversation.config.image_poll_cold_timeout_secs)

    def test_poll_timeout_keeps_conversation_id_for_failure_log(self):
        backend = FakeImageBackend()

        def fake_events(*args, **kwargs):
            yield _event(conversation_id="conv-9")

        def fake_resolve(*args, **kwargs):
            raise ImagePollTimeoutError("image request deadline exceeded")

        backend.resolve_conversation_image_urls = fake_resolve
        request = ConversationRequest(
            model="gpt-image-2", prompt="draw a cat",
            images=["data:image/png;base64,AA=="],
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            with self.assertRaises(ImagePollTimeoutError) as raised:
                list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(getattr(raised.exception, "conversation_id", ""), "conv-9")

    def test_app_marker_with_message_but_unknown_tool_state_still_polls(self):
        # tool_invoked 未知时不能把带一句文案的 app marker 直接判死：
        # 线上有 app_ui_marker=true、无 id、但轮询后成功出图的案例。
        backend = FakeImageBackend()

        text = (
            '{"size":"1024x1024","n":1,"referenced_image_ids":'
            '["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],"prompt":null}'
        )

        def fake_events(*args, **kwargs):
            yield _event(
                text=text, app_ui_marker=True,
                tool_invoked=None, turn_use_case="image gen",
            )

        request = ConversationRequest(model="gpt-image-2", prompt="draw a cat")
        with mock.patch.object(conversation, "conversation_events", fake_events):
            outputs = list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(outputs[-1].kind, "result")
        self.assertEqual(backend.downloaded, [["http://img/1"]])


class UnsupportedRefusalTests(unittest.TestCase):
    REFUSAL = (
        "I can’t generate the image directly in this chat.\n\n"
        "Your specified design is clear:\n- **Canvas:** 1152 × 1536 px (3:4 vertical).\n"
        "- **Exact text:** WATCH THE FULL SERIES FREE"
    )

    def test_english_curly_apostrophe_refusal_is_detected(self):
        self.assertEqual(
            conversation.unsupported_app_response_reason(self.REFUSAL),
            "refusal_prompt",
        )

    def test_english_refusal_raises_retryable_unsupported_response(self):
        backend = FakeImageBackend()

        def fake_events(*args, **kwargs):
            yield _event(text=self.REFUSAL, tool_invoked=False, turn_use_case="text")

        request = ConversationRequest(
            model="gpt-image-2.5-sunburst", prompt="make a poster",
            size="1152x1536",
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            with self.assertRaises(conversation.ImageUnsupportedAppResponseError) as raised:
                list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(raised.exception.code, conversation.UNSUPPORTED_APP_RESPONSE_CODE)

    def test_plain_text_message_is_marked_as_text_reply(self):
        # 文生图上游只回普通正文（不是拒绝、不是管道错误）时，也要按
        # text_reply 交给外层换号重试，而不是当成内容违规直接返回给用户。
        backend = FakeImageBackend()
        plain = "Here is a detailed description of the scene you asked for."

        def fake_events(*args, **kwargs):
            yield _event(text=plain, tool_invoked=False, turn_use_case="text")

        request = ConversationRequest(
            model="gpt-image-2.5-sunburst", prompt="make a poster",
            size="1152x1536",
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            outputs = list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(outputs[-1].kind, "message")
        self.assertTrue(outputs[-1].text_reply)
        self.assertFalse(outputs[-1].plumbing_error)


class PromptlessToolCallTests(unittest.TestCase):
    def test_tool_args_without_prompt_use_short_poll(self):
        backend = FakeImageBackend()
        captured: dict = {}

        def fake_resolve(conversation_id, file_ids, sediment_ids, poll=True, poll_timeout_secs=None):
            captured["timeout"] = poll_timeout_secs
            raise ImagePollTimeoutError("image request deadline exceeded")

        backend.resolve_conversation_image_urls = fake_resolve
        text = (
            '{"size":"1024x1536","n":1,"transparent_background":false,'
            '"is_style_transfer":false,'
            '"referenced_image_ids":["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],'
            '"prompt":null}'
        )

        def fake_events(*args, **kwargs):
            yield _event(
                text=text, tool_invoked=True, turn_use_case="image gen",
                image_estimated_duration_ms=17234,
            )

        request = ConversationRequest(
            model="gpt-image-2.6-flare", prompt="edit this image",
            images=["data:image/png;base64,AA=="],
            deadline=time.monotonic() + 120,
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            with self.assertRaises(ImagePollTimeoutError):
                list(conversation.stream_image_outputs(backend, request))

        self.assertTrue(conversation.is_tool_call_without_prompt(text))
        # 预计 17.2s -> 短窗口按 1.5× + 5s ≈ 30.9s，而不是直接 20s 放弃。
        self.assertGreater(captured["timeout"], 30.0)
        self.assertLessEqual(captured["timeout"], conversation.PROMPTLESS_TOOL_CALL_POLL_MAX_SECS)

    def test_promptless_without_estimate_uses_default_window(self):
        backend = FakeImageBackend()
        captured: dict = {}

        def fake_resolve(conversation_id, file_ids, sediment_ids, poll=True, poll_timeout_secs=None):
            captured["timeout"] = poll_timeout_secs
            raise ImagePollTimeoutError("image request deadline exceeded")

        backend.resolve_conversation_image_urls = fake_resolve
        text = (
            '{"size":"1024x1536","n":1,"referenced_image_ids":'
            '["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],"prompt":null}'
        )

        def fake_events(*args, **kwargs):
            yield _event(text=text, tool_invoked=True, turn_use_case="image gen")

        request = ConversationRequest(
            model="gpt-image-2.6-flare", prompt="edit this image",
            images=["data:image/png;base64,AA=="],
            deadline=time.monotonic() + 120,
        )
        with mock.patch.object(conversation, "conversation_events", fake_events):
            with self.assertRaises(ImagePollTimeoutError):
                list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(captured["timeout"], conversation.PROMPTLESS_TOOL_CALL_POLL_SECS)

    def test_normal_tool_args_are_not_treated_as_promptless(self):
        text = (
            '{"size":"1024x1536","n":1,"referenced_image_ids":["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],'
            '"prompt":"a cat"}'
        )

        self.assertFalse(conversation.is_tool_call_without_prompt(text))
        self.assertFalse(conversation.is_tool_call_without_prompt("普通正文，没有工具参数"))


class ResolveAuthAbortTests(unittest.TestCase):
    def _backend(self):
        return OpenAIBackendAPI(access_token="")

    def test_all_auth_failures_skip_fallback_poll(self):
        backend = self._backend()

        def fake_resolve(conversation_id, file_ids, sediment_ids):
            backend.image_resolve_diagnostics.setdefault("resolve_failures", []).append({
                "source": "file",
                "id": "file_00000000aaaaaaaaaaaaaaaaaaaaaaaa",
                "reason": "UpstreamHTTPError('... status=401, code=token_revoked ...')",
            })
            return []

        with mock.patch.object(backend, "_resolve_image_urls", fake_resolve), \
                mock.patch.object(
                    backend, "_poll_image_results",
                    side_effect=AssertionError("401 之后不应再回退轮询"),
                ):
            with self.assertRaises(InvalidAccessTokenError):
                backend.resolve_conversation_image_urls(
                    "conv-1", ["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"], [], poll_timeout_secs=10,
                )

    def test_non_auth_failures_still_fall_back_to_poll(self):
        backend = self._backend()
        calls: dict = {}
        attempts = []

        def fake_resolve(conversation_id, file_ids, sediment_ids):
            attempts.append(1)
            if len(attempts) == 1:
                backend.image_resolve_diagnostics.setdefault("resolve_failures", []).append({
                    "source": "file", "id": "file_x", "reason": "status=404 not found",
                })
                return []
            return ["http://img/after-poll"]

        def fake_poll(*args, **kwargs):
            calls["polled"] = True
            return [], []

        with mock.patch.object(backend, "_resolve_image_urls", fake_resolve), \
                mock.patch.object(backend, "_poll_image_results", fake_poll):
            urls = backend.resolve_conversation_image_urls(
                "conv-1", ["file_x"], [], poll_timeout_secs=10,
            )

        self.assertTrue(calls.get("polled"))
        self.assertEqual(urls, ["http://img/after-poll"])


class DownloadAuthSalvageTests(unittest.TestCase):
    def test_download_401_reresolves_url_with_refreshed_token(self):
        backend = FakeImageBackend()

        def failing_download(urls):
            raise UpstreamHTTPError(
                "image_download", 401,
                {"error": {"message": "Encountered invalidated oauth token", "code": "token_revoked"}},
            )

        backend.download_image_bytes = failing_download
        calls: dict = {}

        class RefreshedBackend:
            def __init__(self, access_token="", deadline=None):
                self.access_token = access_token
                self.trace_id = ""
                self.deadline = deadline

            def resolve_conversation_image_urls(
                    self, conversation_id, file_ids, sediment_ids,
                    poll=True, poll_timeout_secs=None,
            ):
                calls["resolved"] = (conversation_id, list(file_ids), list(sediment_ids), poll)
                return ["http://img/fresh"]

            def download_image_bytes(self, urls):
                calls["urls"] = list(urls)
                return [b"image-bytes"]

        fake_accounts = SimpleNamespace(
            refresh_access_token=lambda token, **kwargs: "token-refreshed",
        )

        def fake_events(*args, **kwargs):
            yield _event(
                conversation_id="conv-3",
                file_ids=["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],
                sediment_ids=["file_00000000aaaaaaaaaaaaaaaaaaaaaaaa"],
            )

        request = ConversationRequest(
            model="gpt-image-2", prompt="draw a cat",
            images=["data:image/png;base64,AA=="],
        )
        with mock.patch.object(conversation, "conversation_events", fake_events), \
                mock.patch.object(conversation, "account_service", fake_accounts), \
                mock.patch.object(conversation, "OpenAIBackendAPI", RefreshedBackend):
            outputs = list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(outputs[-1].kind, "result")
        # 刷新 token 后重新解析了下载地址，而不是拿旧的 401 URL 再撞一次。
        self.assertEqual(calls["resolved"][0], "conv-3")
        self.assertFalse(calls["resolved"][3])
        self.assertEqual(calls["urls"], ["http://img/fresh"])

    def test_download_401_retries_with_refreshed_token_before_switching(self):
        backend = FakeImageBackend()

        def failing_download(urls):
            raise UpstreamHTTPError(
                "image_download", 401,
                {"error": {"message": "Encountered invalidated oauth token", "code": "token_revoked"}},
            )

        backend.download_image_bytes = failing_download

        class RefreshedBackend:
            def __init__(self, access_token="", deadline=None):
                self.access_token = access_token
                self.trace_id = ""
                self.deadline = deadline

            def download_image_bytes(self, urls):
                return [b"image-bytes"]

        fake_accounts = SimpleNamespace(
            refresh_access_token=lambda token, **kwargs: "token-refreshed",
        )

        def fake_events(*args, **kwargs):
            yield _event(conversation_id="conv-2")

        request = ConversationRequest(
            model="gpt-image-2", prompt="draw a cat",
            images=["data:image/png;base64,AA=="],
        )
        with mock.patch.object(conversation, "conversation_events", fake_events), \
                mock.patch.object(conversation, "account_service", fake_accounts), \
                mock.patch.object(conversation, "OpenAIBackendAPI", RefreshedBackend):
            outputs = list(conversation.stream_image_outputs(backend, request))

        self.assertEqual(outputs[-1].kind, "result")
        self.assertTrue(backend.image_resolve_diagnostics.get("download_auth_failed"))


if __name__ == "__main__":
    unittest.main()
