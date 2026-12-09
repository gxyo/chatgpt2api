import unittest
from unittest import mock

from services.register import openai_register, task_process


class FakeRegister:
    """按顺序抛出 CloudflareChallengeError，用完后返回成功结果。"""

    def __init__(self, failures: int, error: Exception | None = None) -> None:
        self.failures = failures
        self.calls = 0
        self.error = error or openai_register.CloudflareChallengeError("cf")

    def __call__(self, index, proxy):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return {"email": f"user{self.calls}@example.com"}


class RegisterTaskCloudflareRetryTests(unittest.TestCase):
    def _run(self, fake, retries=2, backoff=30):
        with mock.patch(
            "services.register.playwright_register.register", fake
        ), mock.patch.object(
            task_process, "CLOUDFLARE_RETRY_ATTEMPTS", retries
        ), mock.patch.object(
            task_process, "CLOUDFLARE_RETRY_BACKOFF_SECONDS", backoff
        ), mock.patch.object(
            task_process.time, "sleep"
        ) as sleep_mock, mock.patch.object(
            openai_register, "step"
        ) as step_mock, mock.patch.dict(
            openai_register.config, {"engine": "playwright", "proxy": ""}
        ):
            try:
                result = task_process._run_registration(1)
            finally:
                pass
        return result, fake, sleep_mock, step_mock

    def test_cloudflare_failure_is_retried(self):
        fake = FakeRegister(failures=1)
        result, fake, sleep, step = self._run(fake, retries=2, backoff=30)

        self.assertEqual(result["email"], "user2@example.com")
        self.assertEqual(fake.calls, 2)
        # 第一次重试退避 30s。
        sleep.assert_called_once_with(30)
        self.assertTrue(
            any("Cloudflare" in str(call.args[1]) for call in step.call_args_list)
        )

    def test_cloudflare_retries_are_bounded(self):
        fake = FakeRegister(failures=99)
        with self.assertRaises(openai_register.CloudflareChallengeError):
            self._run(fake, retries=2, backoff=10)

        self.assertEqual(fake.calls, 3)

    def test_other_failures_are_not_retried(self):
        fake = FakeRegister(failures=99, error=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self._run(fake, retries=2, backoff=10)

        self.assertEqual(fake.calls, 1)

    def test_retries_can_be_disabled(self):
        fake = FakeRegister(failures=1)
        with self.assertRaises(openai_register.CloudflareChallengeError):
            self._run(fake, retries=0, backoff=10)

        self.assertEqual(fake.calls, 1)


if __name__ == "__main__":
    unittest.main()
