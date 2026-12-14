from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import sys
from pathlib import Path
import time

from services.storage.base import StorageBackend

BASE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = BASE_DIR / "config.json"
VERSION_FILE = BASE_DIR / "VERSION"

DEFAULT_UPSTREAM_MODEL_NAME = "gpt-5-5"
THINKING_EFFORT_CHOICES = ("auto", "standard", "extended", "max")
DEFAULT_THINKING_EFFORT = "auto"

DEFAULT_IMAGE_POLL_TIMEOUT_SECS = 75
# 主链路 SSE 结束时一个图片 id 都没带（不是「有 id 但还没落盘」）时，轮询最多等
# 这么久就换号。正常出图会在 SSE 里直接带 file_ids；没有 id 往往是这一轮根本没
# 开始生成，等满整个 image_poll_timeout_secs 只是白等。
DEFAULT_IMAGE_POLL_COLD_TIMEOUT_SECS = 40
# 单次尝试里「读 SSE 等图」的上限。上游出图慢时，如果把整个请求预算都耗在流上，
# 预算归零后连「查对话里有没有图」的机会都没有，只能报超时。
DEFAULT_IMAGE_STREAM_WAIT_SECS = 40
# 换号重试时允许额外续的预算（整个请求只续一次）。晚到的 401 / 轮询超时常常
# 发生在预算只剩十几秒时，不续一点预算，重试必然来不及。
DEFAULT_IMAGE_RETRY_EXTENSION_SECS = 30
MAX_IMAGE_RETRY_EXTENSION_SECS = 120
# 生图失败后换号重新生成的次数。留空/0 = 不重试，保持原有行为。
DEFAULT_IMAGE_GENERATION_RETRY_COUNT = 0
# 客户端一次请求最多生成多少张（n 的上限）。默认 4；可在设置页调整，硬上限 10。
DEFAULT_IMAGE_MAX_N = 4
MAX_IMAGE_MAX_N = 10
DEFAULT_IMAGE_CLEANUP_INTERVAL_DAYS = 1
DEFAULT_IMAGE_CLEANUP_TIME = "03:00"
IMAGE_CLEANUP_INTERVAL_CHOICES = {1, 3, 5, 7}
# 定时清理除了「每 N 天 + 固定时刻」，还支持「每 N 分钟」：
# 保存后从当前时间起算，之后每隔 N 分钟清一次。
DEFAULT_IMAGE_CLEANUP_INTERVAL_MINUTES = 60
MAX_IMAGE_CLEANUP_INTERVAL_MINUTES = 10080  # 一周；再长就没必要按分钟算了
DEFAULT_LOG_RETENTION_DAYS = 30
# 每日自动清理的默认时刻（北京时间）。图片清理默认也是 03:00，两个任务各自独立。
DEFAULT_LOG_CLEANUP_TIME = "03:00"
# 上限十年：再长的保留期没有意义，也挡住了手滑填进来的天文数字。
MAX_LOG_RETENTION_DAYS = 3650
# 「无可用生图额度」提示语的长度上限：这是个错误文案，不是留言板。
MAX_IMAGE_QUOTA_ERROR_MESSAGE_LENGTH = 200
# 「不支持的应用响应」提示语同样只做错误文案，长度上限保持一致。
MAX_IMAGE_UNSUPPORTED_RESPONSE_MESSAGE_LENGTH = 200

DEFAULT_CHAT_COMPLETION_CACHE = {
    "enabled": True,
    "ttl_seconds": 60,
    "max_entries": 256,
    "dedupe_inflight": True,
    "stream_cache": True,
    "normalize_messages": True,
    "drop_adjacent_duplicates": True,
    "drop_assistant_history": False,
}

def _normalize_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        return default
    if value is None:
        return default
    return bool(value)


def _normalize_positive_int(value: object, default: int, minimum: int = 0) -> int:
    try:
        normalized = int(value)
    except (OverflowError, TypeError, ValueError):
        normalized = default
    return max(minimum, normalized)


_MISSING = object()


def _normalize_optional_interval(value: object, default: int | None = None, minimum: int = 1) -> int | None:
    if value is _MISSING:
        return default
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        normalized = int(value)
    except (OverflowError, TypeError, ValueError):
        return default
    if normalized <= 0:
        return None
    return max(minimum, normalized)


def _normalize_image_cleanup_interval_days(value: object) -> int:
    try:
        normalized = int(value)
    except (OverflowError, TypeError, ValueError):
        return DEFAULT_IMAGE_CLEANUP_INTERVAL_DAYS
    return normalized if normalized in IMAGE_CLEANUP_INTERVAL_CHOICES else DEFAULT_IMAGE_CLEANUP_INTERVAL_DAYS


def _normalize_image_cleanup_interval_unit(value: object) -> str:
    return "minutes" if str(value or "").strip().lower() == "minutes" else "days"


def _normalize_image_cleanup_interval_minutes(value: object) -> int:
    try:
        normalized = int(value)
    except (OverflowError, TypeError, ValueError):
        return DEFAULT_IMAGE_CLEANUP_INTERVAL_MINUTES
    return min(max(normalized, 1), MAX_IMAGE_CLEANUP_INTERVAL_MINUTES)


def _normalize_log_retention_days(value: object) -> int:
    try:
        normalized = int(value)
    except (OverflowError, TypeError, ValueError):
        return DEFAULT_LOG_RETENTION_DAYS
    return min(max(normalized, 1), MAX_LOG_RETENTION_DAYS)


def _normalize_image_cleanup_time(value: object) -> str:
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return DEFAULT_IMAGE_CLEANUP_TIME
    try:
        hour, minute = (int(part) for part in parts)
    except ValueError:
        return DEFAULT_IMAGE_CLEANUP_TIME
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return DEFAULT_IMAGE_CLEANUP_TIME
    return f"{hour:02d}:{minute:02d}"


def _normalize_image_quota_error_message(value: object) -> str:
    # 留空 = 不改写，继续把上游原文 no available image quota 返回给用户。
    return str(value or "").strip()[:MAX_IMAGE_QUOTA_ERROR_MESSAGE_LENGTH]


def _normalize_image_unsupported_response_message(value: object) -> str:
    # 留空 = 用内置文案「上游返回了不支持的应用响应（没有生成图片文件）」。
    return str(value or "").strip()[:MAX_IMAGE_UNSUPPORTED_RESPONSE_MESSAGE_LENGTH]


def _normalize_image_generation_retry_count(value: object) -> int:
    """留空/非法值按 0 处理（不重试）；负数同样收口到 0。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_IMAGE_GENERATION_RETRY_COUNT
    return _normalize_positive_int(value, DEFAULT_IMAGE_GENERATION_RETRY_COUNT, 0)


def _normalize_upstream_model_name(value: object) -> str:
    return str(value or "").strip() or DEFAULT_UPSTREAM_MODEL_NAME


def _normalize_thinking_effort(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in THINKING_EFFORT_CHOICES else DEFAULT_THINKING_EFFORT


def _normalize_model_pricing(value: object) -> dict[str, float]:
    """模型单价表：保留 0（免费），丢弃非法、负数和非有限值。"""
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for raw_model, raw_price in value.items():
        model = str(raw_model or "").strip()
        if not model or isinstance(raw_price, bool):
            continue
        try:
            price = float(raw_price)
        except (OverflowError, TypeError, ValueError):
            continue
        if not math.isfinite(price) or price < 0:
            continue
        result[model] = round(price, 6)
    return result


def _normalize_hidden_pricing_models(value: object) -> list[str]:
    """定价表中被手动隐藏的模型名（只影响设置页展示，不影响计费）。"""
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        model = str(item or "").strip()
        if model and model not in seen:
            seen.add(model)
            result.append(model)
    return result


def _normalize_log_cleanup_time(value: object) -> str:
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return DEFAULT_LOG_CLEANUP_TIME
    try:
        hour, minute = (int(part) for part in parts)
    except ValueError:
        return DEFAULT_LOG_CLEANUP_TIME
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return DEFAULT_LOG_CLEANUP_TIME
    return f"{hour:02d}:{minute:02d}"


def _normalize_chat_completion_cache_settings(value: object) -> dict[str, object]:
    source = value if isinstance(value, dict) else {}
    return {
        "enabled": _normalize_bool(source.get("enabled"), DEFAULT_CHAT_COMPLETION_CACHE["enabled"]),
        "ttl_seconds": _normalize_positive_int(
            source.get("ttl_seconds"),
            int(DEFAULT_CHAT_COMPLETION_CACHE["ttl_seconds"]),
            0,
        ),
        "max_entries": _normalize_positive_int(
            source.get("max_entries"),
            int(DEFAULT_CHAT_COMPLETION_CACHE["max_entries"]),
            1,
        ),
        "dedupe_inflight": _normalize_bool(
            source.get("dedupe_inflight"),
            bool(DEFAULT_CHAT_COMPLETION_CACHE["dedupe_inflight"]),
        ),
        "stream_cache": _normalize_bool(
            source.get("stream_cache"),
            bool(DEFAULT_CHAT_COMPLETION_CACHE["stream_cache"]),
        ),
        "normalize_messages": _normalize_bool(
            source.get("normalize_messages"),
            bool(DEFAULT_CHAT_COMPLETION_CACHE["normalize_messages"]),
        ),
        "drop_adjacent_duplicates": _normalize_bool(
            source.get("drop_adjacent_duplicates"),
            bool(DEFAULT_CHAT_COMPLETION_CACHE["drop_adjacent_duplicates"]),
        ),
        "drop_assistant_history": _normalize_bool(
            source.get("drop_assistant_history"),
            bool(DEFAULT_CHAT_COMPLETION_CACHE["drop_assistant_history"]),
        ),
    }


@dataclass(frozen=True)
class LoadedSettings:
    auth_key: str
    refresh_account_interval_minute: int | None
    refresh_all_accounts_interval_minute: int | None


def _normalize_auth_key(value: object) -> str:
    return str(value or "").strip()


def _is_invalid_auth_key(value: object) -> bool:
    return _normalize_auth_key(value) == ""


def _read_json_object(path: Path, *, name: str) -> dict[str, object]:
    if not path.exists():
        return {}
    if path.is_dir():
        print(
            f"Warning: {name} at '{path}' is a directory, ignoring it and falling back to other configuration sources.",
            file=sys.stderr,
        )
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _load_settings() -> LoadedSettings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    raw_config = _read_json_object(CONFIG_FILE, name="config.json")
    auth_key = _normalize_auth_key(os.getenv("CHATGPT2API_AUTH_KEY") or raw_config.get("auth-key"))
    if _is_invalid_auth_key(auth_key):
        raise ValueError(
            "❌ auth-key 未设置！\n"
            "请在环境变量 CHATGPT2API_AUTH_KEY 中设置，或者在 config.json 中填写 auth-key。"
        )

    refresh_interval = _normalize_optional_interval(raw_config.get("refresh_account_interval_minute", _MISSING), 5)
    refresh_all_interval = _normalize_optional_interval(raw_config.get("refresh_all_accounts_interval_minute", _MISSING))

    return LoadedSettings(
        auth_key=auth_key,
        refresh_account_interval_minute=refresh_interval,
        refresh_all_accounts_interval_minute=refresh_all_interval,
    )


class ConfigStore:
    def __init__(self, path: Path):
        self.path = path
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.data = self._load()
        self._storage_backend: StorageBackend | None = None
        if _is_invalid_auth_key(self.auth_key):
            raise ValueError(
                "❌ auth-key 未设置！\n"
                "请按以下任意一种方式解决：\n"
                "1. 在 Render 的 Environment 变量中添加：\n"
                "   CHATGPT2API_AUTH_KEY = your_real_auth_key\n"
                "2. 或者在 config.json 中填写：\n"
                '   "auth-key": "your_real_auth_key"'
            )

    def _load(self) -> dict[str, object]:
        return _read_json_object(self.path, name="config.json")

    def _save(self) -> None:
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @property
    def auth_key(self) -> str:
        return _normalize_auth_key(os.getenv("CHATGPT2API_AUTH_KEY") or self.data.get("auth-key"))

    @property
    def accounts_file(self) -> Path:
        return DATA_DIR / "accounts.json"

    @property
    def refresh_account_interval_minute(self) -> int | None:
        return _normalize_optional_interval(self.data.get("refresh_account_interval_minute", _MISSING), 5)

    @property
    def refresh_all_accounts_interval_minute(self) -> int | None:
        return _normalize_optional_interval(self.data.get("refresh_all_accounts_interval_minute", _MISSING))

    @property
    def image_retention_days(self) -> int:
        try:
            return max(1, int(self.data.get("image_retention_days", 30)))
        except (TypeError, ValueError):
            return 30

    @property
    def image_quota_error_message(self) -> str:
        """号池无可用生图额度时给用户返回的文案；留空表示返回上游原文。"""
        return _normalize_image_quota_error_message(self.data.get("image_quota_error_message"))

    @property
    def image_unsupported_response_message(self) -> str:
        """上游返回应用/文本响应、没有图片时给用户看的文案；留空用内置文案。"""
        return _normalize_image_unsupported_response_message(
            self.data.get("image_unsupported_response_message")
        )

    @property
    def log_retention_days(self) -> int:
        return _normalize_log_retention_days(self.data.get("log_retention_days", DEFAULT_LOG_RETENTION_DAYS))

    @property
    def log_auto_cleanup(self) -> bool:
        # 默认关闭：自动清理会真的删数据，必须由用户显式打开。
        return self.data.get("log_auto_cleanup") is True

    @property
    def log_cleanup_time(self) -> str:
        return _normalize_log_cleanup_time(self.data.get("log_cleanup_time"))

    @property
    def image_cleanup_interval_days(self) -> int:
        return _normalize_image_cleanup_interval_days(self.data.get("image_cleanup_interval_days"))

    @property
    def image_cleanup_time(self) -> str:
        return _normalize_image_cleanup_time(self.data.get("image_cleanup_time"))

    @property
    def image_cleanup_enabled(self) -> bool:
        """图片定时清理总开关。

        默认开启，保持原有「配置了周期就执行」的行为；关闭后只是不再自动清理，
        手动按日期删除不受影响。
        """
        return _normalize_bool(self.data.get("image_cleanup_enabled", True))

    @property
    def image_cleanup_keep_today(self) -> bool:
        """定时清理是否保留当天图片。

        默认关闭，保持原有「删除到执行日期」的行为；开启后只在执行日之前删，
        执行日 00:00 之后生成的图片会留到下一次清理。
        """
        return _normalize_bool(self.data.get("image_cleanup_keep_today", False))

    @property
    def log_cleanup_include_register(self) -> bool:
        """每天自动清理日志时是否包含注册日志；默认包含。"""
        return _normalize_bool(self.data.get("log_cleanup_include_register", True))

    @property
    def log_cleanup_keep_today(self) -> bool:
        """日志清理是否保留当天日志。

        默认开启，与原有按天保留的行为一致；关闭后定时/立即清理还会删掉
        当天清理时刻之前已经写入的日志。
        """
        return _normalize_bool(self.data.get("log_cleanup_keep_today", True))

    @property
    def image_cleanup_interval_unit(self) -> str:
        """定时清理周期单位：days（每 N 天固定时刻）/ minutes（每 N 分钟）。"""
        return _normalize_image_cleanup_interval_unit(self.data.get("image_cleanup_interval_unit"))

    @property
    def image_cleanup_interval_minutes(self) -> int:
        return _normalize_image_cleanup_interval_minutes(self.data.get("image_cleanup_interval_minutes"))

    @property
    def image_cleanup_schedule_configured(self) -> bool:
        if self.image_cleanup_interval_unit == "minutes":
            return "image_cleanup_interval_minutes" in self.data
        return "image_cleanup_interval_days" in self.data and "image_cleanup_time" in self.data

    @property
    def image_poll_timeout_secs(self) -> int:
        try:
            return max(1, int(self.data.get("image_poll_timeout_secs", DEFAULT_IMAGE_POLL_TIMEOUT_SECS)))
        except (TypeError, ValueError):
            return DEFAULT_IMAGE_POLL_TIMEOUT_SECS

    @property
    def image_poll_cold_timeout_secs(self) -> int:
        """SSE 没给任何图片 id 时的轮询上限。

        正常的生图/图生图会在主链路 SSE 里带 `file_ids`/`sediment_ids`；一个都没有
        说明这一轮大概率根本没开始生成。继续按 `image_poll_timeout_secs` 等到预算
        耗尽，线上实测就是白等 100s 左右，之后换号 20s 就出图了。
        """
        try:
            return max(
                1,
                int(self.data.get("image_poll_cold_timeout_secs", DEFAULT_IMAGE_POLL_COLD_TIMEOUT_SECS)),
            )
        except (TypeError, ValueError):
            return DEFAULT_IMAGE_POLL_COLD_TIMEOUT_SECS

    @property
    def image_poll_interval_secs(self) -> float:
        try:
            return max(0.5, float(self.data.get("image_poll_interval_secs", 10.0)))
        except (TypeError, ValueError):
            return 10.0

    @property
    def image_poll_initial_wait_secs(self) -> float:
        """Image generation upstream takes ~30s; polling immediately wastes requests
        and trips a transient 429. Default 10s gives the conversation document time
        to commit before the first poll."""
        try:
            return max(0.0, float(self.data.get("image_poll_initial_wait_secs", 10.0)))
        except (TypeError, ValueError):
            return 10.0

    @property
    def image_generation_retry_count(self) -> int:
        """生图失败后换号重新生成的次数；0 表示不重试。"""
        return _normalize_image_generation_retry_count(self.data.get("image_generation_retry_count"))

    @property
    def image_stream_wait_secs(self) -> float:
        """单次尝试里「读 SSE 等图」的上限（秒）。

        到点还没拿到图片 id 就主动结束读流、改用轮询查对话结果，而不是把整个
        请求预算都耗在一条不吐图的 SSE 上。上限不会超过请求总预算。
        """
        try:
            value = float(self.data.get("image_stream_wait_secs", DEFAULT_IMAGE_STREAM_WAIT_SECS))
        except (TypeError, ValueError):
            value = float(DEFAULT_IMAGE_STREAM_WAIT_SECS)
        if value <= 0:
            value = float(DEFAULT_IMAGE_STREAM_WAIT_SECS)
        return min(value, float(self.image_poll_timeout_secs))

    @property
    def image_retry_extension_secs(self) -> int:
        """换号重试时最多额外续的秒数；0 表示不续（保持原有的硬预算行为）。"""
        try:
            value = int(self.data.get("image_retry_extension_secs", DEFAULT_IMAGE_RETRY_EXTENSION_SECS))
        except (TypeError, ValueError):
            value = DEFAULT_IMAGE_RETRY_EXTENSION_SECS
        return max(0, min(MAX_IMAGE_RETRY_EXTENSION_SECS, value))

    @property
    def image_max_n(self) -> int:
        """图片接口一次请求的 n 上限；客户端超过这个值返回 400。"""
        try:
            value = int(self.data.get("image_max_n", DEFAULT_IMAGE_MAX_N))
        except (TypeError, ValueError):
            value = DEFAULT_IMAGE_MAX_N
        return min(MAX_IMAGE_MAX_N, max(1, value))

    @property
    def image_account_concurrency(self) -> int:
        try:
            return max(1, int(self.data.get("image_account_concurrency", 3)))
        except (TypeError, ValueError):
            return 3

    @property
    def image_parallel_generation(self) -> bool:
        value = self.data.get("image_parallel_generation", True)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @property
    def auto_remove_invalid_accounts(self) -> bool:
        value = self.data.get("auto_remove_invalid_accounts", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @property
    def auto_remove_rate_limited_accounts(self) -> bool:
        value = self.data.get("auto_remove_rate_limited_accounts", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @property
    def log_levels(self) -> list[str]:
        levels = self.data.get("log_levels")
        if not isinstance(levels, list):
            return []
        allowed = {"debug", "info", "warning", "error"}
        return [level for item in levels if (level := str(item or "").strip().lower()) in allowed]

    @property
    def default_upstream_model_name(self) -> str:
        return _normalize_upstream_model_name(self.data.get("default_upstream_model_name"))

    @property
    def default_thinking_effort(self) -> str:
        return _normalize_thinking_effort(self.data.get("default_thinking_effort"))

    @property
    def model_pricing(self) -> dict[str, float]:
        return _normalize_model_pricing(self.data.get("model_pricing"))

    @property
    def hidden_pricing_models(self) -> list[str]:
        return _normalize_hidden_pricing_models(self.data.get("hidden_pricing_models"))

    @property
    def images_dir(self) -> Path:
        path = DATA_DIR / "images"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def image_thumbnails_dir(self) -> Path:
        path = DATA_DIR / "image_thumbnails"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def cleanup_old_images(self) -> int:
        cutoff = time.time() - self.image_retention_days * 86400
        removed = 0
        for path in self.images_dir.rglob("*"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        for path in sorted((p for p in self.images_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                path.rmdir()
            except OSError:
                pass
        return removed

    @property
    def base_url(self) -> str:
        return str(
            os.getenv("CHATGPT2API_BASE_URL")
            or self.data.get("base_url")
            or ""
        ).strip().rstrip("/")

    @property
    def app_version(self) -> str:
        try:
            value = VERSION_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return "0.0.0"
        return value or "0.0.0"

    def get(self) -> dict[str, object]:
        data = dict(self.data)
        data["refresh_account_interval_minute"] = self.refresh_account_interval_minute
        data["refresh_all_accounts_interval_minute"] = self.refresh_all_accounts_interval_minute
        data["image_retention_days"] = self.image_retention_days
        data["image_quota_error_message"] = self.image_quota_error_message
        data["image_unsupported_response_message"] = self.image_unsupported_response_message
        data["log_retention_days"] = self.log_retention_days
        data["log_auto_cleanup"] = self.log_auto_cleanup
        data["log_cleanup_time"] = self.log_cleanup_time
        data["image_cleanup_interval_days"] = self.image_cleanup_interval_days
        data["image_cleanup_interval_unit"] = self.image_cleanup_interval_unit
        data["image_cleanup_interval_minutes"] = self.image_cleanup_interval_minutes
        data["image_cleanup_time"] = self.image_cleanup_time
        data["image_cleanup_enabled"] = self.image_cleanup_enabled
        data["image_cleanup_keep_today"] = self.image_cleanup_keep_today
        data["log_cleanup_keep_today"] = self.log_cleanup_keep_today
        data["log_cleanup_include_register"] = self.log_cleanup_include_register
        data["image_poll_timeout_secs"] = self.image_poll_timeout_secs
        data["image_poll_cold_timeout_secs"] = self.image_poll_cold_timeout_secs
        data["image_poll_interval_secs"] = self.image_poll_interval_secs
        data["image_poll_initial_wait_secs"] = self.image_poll_initial_wait_secs
        data["image_stream_wait_secs"] = self.image_stream_wait_secs
        data["image_retry_extension_secs"] = self.image_retry_extension_secs
        data["image_generation_retry_count"] = self.image_generation_retry_count
        data["image_max_n"] = self.image_max_n
        data["image_account_concurrency"] = self.image_account_concurrency
        data["image_parallel_generation"] = self.image_parallel_generation
        data["auto_remove_invalid_accounts"] = self.auto_remove_invalid_accounts
        data["auto_remove_rate_limited_accounts"] = self.auto_remove_rate_limited_accounts
        data["log_levels"] = self.log_levels
        data["default_upstream_model_name"] = self.default_upstream_model_name
        data["default_thinking_effort"] = self.default_thinking_effort
        data["model_pricing"] = self.model_pricing
        data["hidden_pricing_models"] = self.hidden_pricing_models
        data["chat_completion_cache"] = self.get_chat_completion_cache_settings()
        data.pop("auth-key", None)
        return data

    def get_proxy_settings(self) -> str:
        return str(self.data.get("proxy") or "").strip()

    def update(self, data: dict[str, object]) -> dict[str, object]:
        next_data = dict(self.data)
        next_data.update(dict(data or {}))
        # 超分功能已移除：旧配置里残留的开关不再保留，下次保存时一并清掉。
        next_data.pop("image_upscale_enabled", None)
        if "refresh_account_interval_minute" in next_data:
            next_data["refresh_account_interval_minute"] = _normalize_optional_interval(
                next_data.get("refresh_account_interval_minute"), 5
            )
        if "refresh_all_accounts_interval_minute" in next_data:
            next_data["refresh_all_accounts_interval_minute"] = _normalize_optional_interval(
                next_data.get("refresh_all_accounts_interval_minute")
            )
        if "image_cleanup_interval_days" in next_data:
            next_data["image_cleanup_interval_days"] = _normalize_image_cleanup_interval_days(
                next_data.get("image_cleanup_interval_days")
            )
        if "image_cleanup_time" in next_data:
            next_data["image_cleanup_time"] = _normalize_image_cleanup_time(next_data.get("image_cleanup_time"))
        if "image_cleanup_interval_unit" in next_data:
            next_data["image_cleanup_interval_unit"] = _normalize_image_cleanup_interval_unit(
                next_data.get("image_cleanup_interval_unit")
            )
        if "image_cleanup_interval_minutes" in next_data:
            next_data["image_cleanup_interval_minutes"] = _normalize_image_cleanup_interval_minutes(
                next_data.get("image_cleanup_interval_minutes")
            )
        if "image_cleanup_enabled" in next_data:
            next_data["image_cleanup_enabled"] = _normalize_bool(
                next_data.get("image_cleanup_enabled"), True
            )
        if "image_cleanup_keep_today" in next_data:
            next_data["image_cleanup_keep_today"] = _normalize_bool(
                next_data.get("image_cleanup_keep_today"), False
            )
        if "log_cleanup_keep_today" in next_data:
            next_data["log_cleanup_keep_today"] = _normalize_bool(
                next_data.get("log_cleanup_keep_today"), True
            )
        if "log_cleanup_include_register" in next_data:
            next_data["log_cleanup_include_register"] = _normalize_bool(
                next_data.get("log_cleanup_include_register"), True
            )
        if "image_quota_error_message" in next_data:
            next_data["image_quota_error_message"] = _normalize_image_quota_error_message(
                next_data.get("image_quota_error_message")
            )
        if "image_unsupported_response_message" in next_data:
            next_data["image_unsupported_response_message"] = (
                _normalize_image_unsupported_response_message(
                    next_data.get("image_unsupported_response_message")
                )
            )
        if "log_retention_days" in next_data:
            next_data["log_retention_days"] = _normalize_log_retention_days(next_data.get("log_retention_days"))
        if "log_cleanup_time" in next_data:
            next_data["log_cleanup_time"] = _normalize_log_cleanup_time(next_data.get("log_cleanup_time"))
        if "chat_completion_cache" in next_data:
            next_data["chat_completion_cache"] = _normalize_chat_completion_cache_settings(
                next_data.get("chat_completion_cache")
            )
        if "image_generation_retry_count" in next_data:
            next_data["image_generation_retry_count"] = _normalize_image_generation_retry_count(
                next_data.get("image_generation_retry_count")
            )
        if "image_poll_cold_timeout_secs" in next_data:
            next_data["image_poll_cold_timeout_secs"] = _normalize_positive_int(
                next_data.get("image_poll_cold_timeout_secs"),
                DEFAULT_IMAGE_POLL_COLD_TIMEOUT_SECS,
                1,
            )
        if "image_stream_wait_secs" in next_data:
            next_data["image_stream_wait_secs"] = _normalize_positive_int(
                next_data.get("image_stream_wait_secs"),
                DEFAULT_IMAGE_STREAM_WAIT_SECS,
                1,
            )
        if "image_retry_extension_secs" in next_data:
            next_data["image_retry_extension_secs"] = min(
                MAX_IMAGE_RETRY_EXTENSION_SECS,
                _normalize_positive_int(
                    next_data.get("image_retry_extension_secs"),
                    DEFAULT_IMAGE_RETRY_EXTENSION_SECS,
                    0,
                ),
            )
        if "image_max_n" in next_data:
            next_data["image_max_n"] = min(
                MAX_IMAGE_MAX_N,
                _normalize_positive_int(
                    next_data.get("image_max_n"), DEFAULT_IMAGE_MAX_N, 1,
                ),
            )
        if "default_upstream_model_name" in next_data:
            next_data["default_upstream_model_name"] = _normalize_upstream_model_name(
                next_data.get("default_upstream_model_name")
            )
        if "default_thinking_effort" in next_data:
            next_data["default_thinking_effort"] = _normalize_thinking_effort(
                next_data.get("default_thinking_effort")
            )
        if "model_pricing" in next_data:
            next_data["model_pricing"] = _normalize_model_pricing(next_data.get("model_pricing"))
        if "hidden_pricing_models" in next_data:
            next_data["hidden_pricing_models"] = _normalize_hidden_pricing_models(
                next_data.get("hidden_pricing_models")
            )
        self.data = next_data
        self._save()
        return self.get()

    def get_chat_completion_cache_settings(self) -> dict[str, object]:
        return _normalize_chat_completion_cache_settings(self.data.get("chat_completion_cache"))

    def get_storage_backend(self) -> StorageBackend:
        """获取存储后端实例（单例）"""
        if self._storage_backend is None:
            from services.storage.factory import create_storage_backend
            self._storage_backend = create_storage_backend(DATA_DIR)
        return self._storage_backend


config = ConfigStore(CONFIG_FILE)
