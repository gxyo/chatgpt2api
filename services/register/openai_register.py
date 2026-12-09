from __future__ import annotations

import json
import random
import re
import secrets
import string
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests as std_requests
import urllib3
from curl_cffi import requests as curl_requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from services.account_service import account_service
from services.register import mail_provider
from utils.beijing_time import beijing_now
from utils.helper import describe_exception

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
base_dir = Path(__file__).resolve().parent
config = {
    "mail": {
        "request_timeout": 30,
        "wait_timeout": 30,
        "wait_interval": 2,
        "providers": [],
    },
    "proxy": "",
    "total": 10,
    "threads": 3,
    "engine": "playwright",
    "domain_cooldown": 0,
}
register_config_file = base_dir.parents[1] / "data" / "register.json"
try:
    saved_config = json.loads(register_config_file.read_text(encoding="utf-8"))
    config.update({key: saved_config[key] for key in ("mail", "proxy", "total", "threads", "engine", "domain_cooldown") if key in saved_config})
except Exception:
    pass

auth_base = "https://auth.openai.com"
platform_base = "https://platform.openai.com"
platform_oauth_client_id = "app_2SKx67EdpoN0G6j64rFvigXD"
platform_oauth_redirect_uri = f"{platform_base}/auth/callback"
platform_oauth_audience = "https://api.openai.com/v1"
platform_auth0_client = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
user_agent = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)
sec_ch_ua = '"Google Chrome";v="145", "Not?A_Brand";v="8", "Chromium";v="145"'
sec_ch_ua_full_version_list = '"Chromium";v="145.0.0.0", "Not:A-Brand";v="99.0.0.0", "Google Chrome";v="145.0.0.0"'
default_timeout = 30
print_lock = threading.Lock()
stats_lock = threading.Lock()
stats = {"done": 0, "success": 0, "fail": 0, "start_time": 0.0}
register_log_sink = None


class CloudflareChallengeError(RuntimeError):
    """浏览器被 Cloudflare 人机验证拦住（当前出口 IP 被风控）。

    单独成类，是为了让任务层能识别「这次失败不值得当成坏邮箱/坏流程」：
    换一个浏览器和邮箱重试往往能过。真正的修复是换一个干净的出口 IP（代理）。
    """


common_headers = {
    "accept": "application/json",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "no-cache",
    "connection": "keep-alive",
    "content-type": "application/json",
    "dnt": "1",
    "origin": auth_base,
    "priority": "u=1, i",
    "sec-gpc": "1",
    "sec-ch-ua": sec_ch_ua,
    "sec-ch-ua-arch": '"x86_64"',
    "sec-ch-ua-bitness": '"64"',
    "sec-ch-ua-full-version-list": sec_ch_ua_full_version_list,
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-model": '""',
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-platform-version": '"10.0.0"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "user-agent": user_agent,
}

navigate_headers = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "max-age=0",
    "connection": "keep-alive",
    "dnt": "1",
    "sec-gpc": "1",
    "sec-ch-ua": sec_ch_ua,
    "sec-ch-ua-arch": '"x86_64"',
    "sec-ch-ua-bitness": '"64"',
    "sec-ch-ua-full-version-list": sec_ch_ua_full_version_list,
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-model": '""',
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-platform-version": '"10.0.0"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
    "user-agent": user_agent,
}


# 每个注册任务的过程记录与现场信息。失败日志要回答的是「失败前走到哪一步、
# 用的哪个邮箱域名」，光有一句错误文案排查不了线上问题。step() 是流程唯一的
# 步骤出口，在那里顺手记一份，不用改注册流程本身。
#
# 注意作用域：引擎跑在一次性子进程里，所以这份记录也是子进程的，必须在子进程
# 收尾时随结果回传（见 task_process.main）；父进程那份只覆盖 worker 自己的步骤。
MAX_TASK_TRACE_LINES = 200
MAX_TASK_TRACE_LINE_CHARS = 500
_task_context: dict[int, dict[str, Any]] = {}
_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _task_slot(index: int) -> dict[str, Any]:
    return _task_context.setdefault(index, {"facts": {}, "steps": []})


def note_task_facts(index: int, **facts: Any) -> None:
    """记下本任务的现场信息（邮箱、域名、邮箱提供商…），失败日志里要用。"""
    with print_lock:
        _task_slot(index)["facts"].update({key: value for key, value in facts.items() if value not in (None, "")})


def task_facts(index: int) -> dict[str, Any]:
    with print_lock:
        return dict(_task_slot(index)["facts"])


def task_trace(index: int) -> list[str]:
    with print_lock:
        return list(_task_slot(index)["steps"])


def drop_task_context(index: int) -> None:
    """任务收尾时丢掉过程记录：补号模式下任务号会一直涨，不清就是稳定的内存泄漏。"""
    with print_lock:
        _task_context.pop(index, None)


def log(text: str, color: str = "") -> None:
    colors = {"red": "\033[31m", "green": "\033[32m", "yellow": "\033[33m"}
    if register_log_sink:
        try:
            register_log_sink(text, color)
        except Exception:
            pass
    with print_lock:
        prefix = colors.get(color, "")
        suffix = "\033[0m" if prefix else ""
        print(f"{prefix}{beijing_now().strftime('%H:%M:%S')} {text}{suffix}")


def step(index: int, text: str, color: str = "") -> None:
    line = f"{beijing_now().strftime('%H:%M:%S')} {text}"[:MAX_TASK_TRACE_LINE_CHARS]
    with print_lock:
        steps = _task_slot(index)["steps"]
        steps.append(line)
        if len(steps) > MAX_TASK_TRACE_LINES:
            del steps[:-MAX_TASK_TRACE_LINES]
    log(f"[任务{index}] {text}", color)


def _mask_proxy(proxy: str) -> str:
    """代理只留协议和主机端口：失败日志要能看出走的哪个代理，但不能带上账密。"""
    value = str(proxy or "").strip()
    if not value:
        return ""
    try:
        parsed = urlparse(value if "://" in value else f"http://{value}")
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:  # 端口不是数字之类
        return "(无法解析)"
    # 认不出来时宁可写「无法解析」，也不能把原文回吐——原文里可能正带着密码。
    if not host or "@" in host or any(char.isspace() for char in host):
        return "(无法解析)"
    if ":" in host:  # IPv6 裸地址要补回方括号，否则和端口分不开
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}{f':{port}' if port else ''}"


def _mailbox_domain(email: str) -> str:
    _, separator, domain = str(email or "").rpartition("@")
    return domain.strip().lower().rstrip(".") if separator else ""


def _step_label(index: int) -> str:
    """最后一步的可读短标签：去掉时间戳和「[任务N] 」前缀。"""
    steps = task_trace(index)
    if not steps:
        return ""
    last = steps[-1].partition(" ")[2] or steps[-1]
    return (last.partition("] ")[2] or last)[:160]


def failure_detail(index: int, error: BaseException | None = None) -> dict[str, Any]:
    """一次注册失败的全部现场，随结果回传主进程，写进注册机失败日志。

    只有子进程里才拿得到过程记录（引擎在子进程跑，`_task_context` 自然也在那边），
    所以这个方法由 task_process 在子进程收尾时调用。
    """
    steps = task_trace(index)
    detail: dict[str, Any] = {
        "engine": str(config.get("engine") or ""),
        "threads": int(config.get("threads") or 0),
        "proxy": _mask_proxy(str(config.get("proxy") or "")),
        **task_facts(index),
        "stage": _step_label(index),
        "step_count": len(steps),
        "steps": steps,
    }
    if error is not None:
        detail["error_type"] = type(error).__name__
        # 异常链摊平，字段名跟调用日志保持一致（日志页的详情弹窗按 upstream_error 渲染）：
        # 注册失败常常是「RuntimeError('提交密码后页面未继续') ← 上游拒绝」这种带
        # __cause__ 的包装，只记最外层文案会把真正的上游响应丢掉。
        detail["upstream_error"] = describe_exception(error)
        detail["traceback"] = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        ).splitlines()[-40:]
    return detail


def _facts_from_steps(steps: list[str]) -> dict[str, Any]:
    """超时/子进程崩溃时没有显式的邮箱记录，从过程记录里回捞一个（尽力而为）。"""
    for line in reversed(steps):
        found = _EMAIL_IN_TEXT.search(str(line))
        if found:
            email = found.group(0)
            return {"email": email, "mail_domain": _mailbox_domain(email)}
    return {}


REGISTER_FAILURE_SUMMARY_LIMIT = 200


def _record_register_failure(
    index: int,
    failure: dict[str, Any],
    detail: dict[str, Any],
    cost: float,
) -> None:
    """把一次注册失败写进注册机失败日志（独立的注册日志页面）。

    只记失败：成功的注册没有排查价值，写进去只会把失败记录挤掉。
    """
    try:
        from services.log_service import LOG_TYPE_REGISTER, log_service

        record: dict[str, Any] = {key: value for key, value in (detail or {}).items() if value not in (None, "", [], {})}
        record.update({
            "status": "failed",
            "task_index": index,
            "error": str(failure.get("error") or "注册失败"),
            "fatal": bool(failure.get("fatal")),
            "duration_ms": int(max(0.0, cost) * 1000),
            "engine": str(config.get("engine") or ""),
            "threads": int(config.get("threads") or 0),
            # 走没走代理是排查的关键一列，直连就写「直连」，别留个空值让人猜。
            "proxy": _mask_proxy(str(config.get("proxy") or "")) or "直连",
        })
        # 空字符串只会让详情里多出一行「key 后面什么都没有」，一律不留。
        record = {key: value for key, value in record.items() if value != ""}
        steps = record.get("steps") if isinstance(record.get("steps"), list) else []
        for key, value in _facts_from_steps([str(item) for item in steps]).items():
            record.setdefault(key, value)
        email = str(record.get("email") or "").strip()
        stage = str(record.get("stage") or "").strip()
        headline = " · ".join(part for part in (email or "未知邮箱", stage or record["error"]) if part)
        log_service.add(LOG_TYPE_REGISTER, f"任务{index} 注册失败：{headline}"[:REGISTER_FAILURE_SUMMARY_LIMIT], record)
    except Exception as error:
        # 记日志永远不能反过来影响注册任务本身。
        print(f"写入注册机失败日志出错: {error}", file=sys.stderr)


def _classify_worker_error(error: Exception) -> tuple[str, bool]:
    """Turn unrecoverable browser launch failures into a concise fatal result."""
    detail = str(error)
    lowered = detail.lower()
    browser_launch_failed = any(
        marker in lowered
        for marker in ("browsertype.launch", "chrome_crashpad_handler", "chromium")
    )
    process_limit_reached = (
        "resource temporarily unavailable" in lowered
        or "cannot fork" in lowered
        or "can't fork" in lowered
        or "pthread_create" in lowered
        or ("posix_spawn" in lowered and ("(11)" in lowered or "errno 11" in lowered))
    )
    if browser_launch_failed and process_limit_reached:
        return (
            "浏览器启动失败：系统无法创建 Chromium 子进程，PID/线程或内存资源已耗尽",
            True,
        )
    return detail, False


def _make_trace_headers() -> dict[str, str]:
    trace_id = str(random.getrandbits(64))
    parent_id = str(random.getrandbits(64))
    return {
        "traceparent": f"00-{uuid.uuid4().hex}-{format(int(parent_id), '016x')}-01",
        "tracestate": "dd=s:1;o:rum",
        "x-datadog-origin": "rum",
        "x-datadog-parent-id": parent_id,
        "x-datadog-sampling-priority": "1",
        "x-datadog-trace-id": trace_id,
    }


from utils.pkce import generate_pkce as _generate_pkce  # noqa: F401


def _random_password(length: int = 16) -> str:
    chars = string.ascii_letters + string.digits + "!@#$%"
    value = list(
        secrets.choice(string.ascii_uppercase)
        + secrets.choice(string.ascii_lowercase)
        + secrets.choice(string.digits)
        + secrets.choice("!@#$%")
        + "".join(secrets.choice(chars) for _ in range(max(0, length - 4)))
    )
    random.shuffle(value)
    return "".join(value)


def _random_name() -> tuple[str, str]:
    return random.choice(["James", "Robert", "John", "Michael", "David", "Mary", "Emma", "Olivia"]), random.choice(
        ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller"]
    )


def _random_birthdate() -> str:
    return f"{random.randint(1996, 2006):04d}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}"


def _response_json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _response_debug_detail(resp, limit: int = 800) -> str:
    if resp is None:
        return ""
    data = _response_json(resp)
    parts = [
        f"url={str(getattr(resp, 'url', '') or '')[:300]}",
        f"content_type={str(getattr(resp, 'headers', {}).get('content-type') or '')}",
    ]
    for key in ("cf-ray", "x-request-id", "openai-processing-ms"):
        value = str(getattr(resp, "headers", {}).get(key) or "").strip()
        if value:
            parts.append(f"{key}={value}")
    if data:
        parts.append(f"json={json.dumps(data, ensure_ascii=False)[:limit]}")
    else:
        parts.append(f"body={str(getattr(resp, 'text', '') or '')[:limit]}")
    return ", ".join(parts)


def _is_cloudflare_challenge(resp) -> bool:
    if resp is None:
        return False
    text = str(getattr(resp, "text", "") or "").lower()
    headers = getattr(resp, "headers", {}) or {}
    cf_mitigated = str(headers.get("cf-mitigated") or "").lower()
    cf_chl_headers = [str(name).lower() for name in headers.keys() if str(name).lower().startswith("cf-chl")]
    return (
        cf_mitigated == "challenge"
        or bool(cf_chl_headers)
        or "challenges.cloudflare.com" in text
        or "<title>just a moment" in text
        or "/cdn-cgi/challenge-platform/" in text
        or "<title>attention required! | cloudflare" in text
        or "cf-chl-" in text
        or "__cf_chl_" in text
        or "cf-browser-verification" in text
    )


def create_mailbox(username: str | None = None) -> dict:
    return mail_provider.create_mailbox(config["mail"], username)


def wait_for_code(mailbox: dict) -> str | None:
    return mail_provider.wait_for_code(config["mail"], mailbox)


from utils.sentinel import SentinelTokenGenerator, build_sentinel_token as _build_sentinel_token_tuple  # noqa: F401


def build_sentinel_token(session: Any, device_id: str, flow: str) -> str:
    """请求 sentinel token，返回 sentinel header 字符串（兼容旧接口）。"""
    sentinel_val, _oai_sc_val = _build_sentinel_token_tuple(session, device_id, flow, user_agent=user_agent, sec_ch_ua=sec_ch_ua)
    return sentinel_val


def _is_socks_proxy(proxy: str) -> bool:
    candidate = str(proxy or "").strip().lower()
    return candidate.startswith(("socks4://", "socks4a://", "socks5://", "socks5h://"))


def create_session(proxy: str = "") -> Any:
    if _is_socks_proxy(proxy):
        return curl_requests.Session(impersonate="chrome", verify=False, proxy=proxy)
    session = std_requests.Session()
    retry = Retry(total=2, connect=2, read=2, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504))
    adapter = HTTPAdapter(max_retries=retry, pool_connections=50, pool_maxsize=50)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.verify = False
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    return session


def request_with_local_retry(session: Any, method: str, url: str, retry_attempts: int = 3, **kwargs):
    last_error = ""
    for _ in range(max(1, retry_attempts)):
        try:
            return session.request(method.upper(), url, timeout=default_timeout, **kwargs), ""
        except Exception as error:
            last_error = str(error)
            time.sleep(1)
    return None, last_error


def validate_otp(session: Any, device_id: str, code: str):
    headers = dict(common_headers)
    headers["referer"] = f"{auth_base}/email-verification"
    headers["oai-device-id"] = device_id
    headers.update(_make_trace_headers())
    resp, error = request_with_local_retry(session, "post", f"{auth_base}/api/accounts/email-otp/validate", json={"code": code}, headers=headers, verify=False)
    if resp is not None and resp.status_code == 200:
        return resp, ""
    headers["openai-sentinel-token"] = build_sentinel_token(session, device_id, "authorize_continue")
    resp, error = request_with_local_retry(session, "post", f"{auth_base}/api/accounts/email-otp/validate", json={"code": code}, headers=headers, verify=False)
    return resp, error


def extract_oauth_callback_params_from_url(url: str) -> dict[str, str] | None:
    if not url:
        return None
    try:
        params = parse_qs(urlparse(url).query)
    except Exception:
        return None
    code = str((params.get("code") or [""])[0]).strip()
    if not code:
        return None
    return {"code": code, "state": str((params.get("state") or [""])[0]).strip(), "scope": str((params.get("scope") or [""])[0]).strip()}


def request_platform_oauth_token(
    session: Any, code: str, code_verifier: str,
    *, client_id: str = "", redirect_uri: str = "", device_id: str = "",
) -> dict:
    """用一次性 code 换 token。

    ``client_id`` / ``redirect_uri`` / ``device_id`` 允许调用方覆盖成「签发 code 的那次
    authorize 实际用的值」：浏览器流程里的 authorize 是上游 SPA 自己发的，它的 client 未必
    还是我们写死的常量，拿旧 client 去换只会拿到 invalid_grant。API 流程自己发 authorize，
    不传覆盖值，走默认常量。
    """
    headers = {
        "accept": "*/*",
        "accept-language": "zh-CN,zh;q=0.9",
        "auth0-client": platform_auth0_client,
        "cache-control": "no-cache",
        "content-type": "application/json",
        "origin": platform_base,
        "pragma": "no-cache",
        "priority": "u=1, i",
        "referer": f"{platform_base}/",
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "user-agent": user_agent,
    }
    if device_id:
        headers["oai-device-id"] = device_id
    resp = session.post(
        f"{auth_base}/api/accounts/oauth/token",
        headers=headers,
        json={
            "client_id": client_id or platform_oauth_client_id,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri or platform_oauth_redirect_uri,
        },
        verify=False,
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OAuth token 交换失败: status={resp.status_code}, body={resp.text[:200]}")
    return _response_json(resp)


class PlatformRegistrar:
    def __init__(self, proxy: str = "") -> None:
        self.session = create_session(proxy)
        self.device_id = str(uuid.uuid4())
        self.code_verifier = ""
        self.platform_auth_code = ""

    def close(self) -> None:
        self.session.close()

    def _navigate_headers(self, referer: str = "") -> dict[str, str]:
        headers = dict(navigate_headers)
        if referer:
            headers["referer"] = referer
        return headers

    def _json_headers(self, referer: str) -> dict[str, str]:
        headers = dict(common_headers)
        headers["referer"] = referer
        headers["oai-device-id"] = self.device_id
        headers.update(_make_trace_headers())
        return headers

    def _platform_authorize(self, email: str, index: int) -> None:
        step(index, "开始 platform authorize")
        self.session.cookies.set("oai-did", self.device_id, domain=".auth.openai.com")
        self.session.cookies.set("oai-did", self.device_id, domain="auth.openai.com")
        self.code_verifier, code_challenge = _generate_pkce()
        params = {
            "issuer": auth_base,
            "client_id": platform_oauth_client_id,
            "audience": platform_oauth_audience,
            "redirect_uri": platform_oauth_redirect_uri,
            "device_id": self.device_id,
            "screen_hint": "login_or_signup",
            "max_age": "0",
            "login_hint": email,
            "scope": "openid profile email offline_access",
            "response_type": "code",
            "response_mode": "query",
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "auth0Client": platform_auth0_client,
        }
        resp, error = request_with_local_retry(self.session, "get", f"{auth_base}/api/accounts/authorize?{urlencode(params)}", headers=self._navigate_headers(f"{platform_base}/"), allow_redirects=True, verify=False)
        if resp is None or resp.status_code != 200:
            err = _response_json(resp).get("error", {}) if resp is not None else {}
            detail = f": {err.get('code', '')} - {err.get('message', '')}".strip(" -") if err else ""
            if _is_cloudflare_challenge(resp):
                raise RuntimeError("被 Cloudflare 拦截，请更换 IP 重试")
            debug = _response_debug_detail(resp)
            status = getattr(resp, "status_code", "unknown")
            raise RuntimeError(error or f"platform_authorize_http_{status}{detail}, {debug}")
        step(index, "platform authorize 完成")

    def _register_user(self, email: str, password: str, index: int) -> None:
        step(index, "开始提交注册密码")
        headers = self._json_headers(f"{auth_base}/create-account/password")
        headers["openai-sentinel-token"] = build_sentinel_token(self.session, self.device_id, "username_password_create")
        resp, error = request_with_local_retry(self.session, "post", f"{auth_base}/api/accounts/user/register", json={"username": email, "password": password}, headers=headers, verify=False)
        if resp is None or resp.status_code != 200:
            data = _response_json(resp) if resp is not None else {}
            if data.get("message") == "Failed to create account. Please try again.":
                step(index, "注册失败提示: 邮箱域名很可能因滥用被封禁，请更换邮箱域名", "yellow")
            detail = f", detail={json.dumps(data, ensure_ascii=False)}" if data else ""
            raise RuntimeError(error or f"user_register_http_{getattr(resp, 'status_code', 'unknown')}{detail}")
        step(index, "提交注册密码完成")

    def _send_otp(self, index: int) -> None:
        step(index, "开始发送验证码")
        resp, error = request_with_local_retry(self.session, "get", f"{auth_base}/api/accounts/email-otp/send", headers=self._navigate_headers(f"{auth_base}/create-account/password"), allow_redirects=True, verify=False)
        if resp is None or resp.status_code not in (200, 302):
            raise RuntimeError(error or f"send_otp_http_{getattr(resp, 'status_code', 'unknown')}")
        step(index, "发送验证码完成")

    def _validate_otp(self, code: str, index: int) -> None:
        step(index, f"开始校验验证码 {code}")
        resp, error = validate_otp(self.session, self.device_id, code)
        if resp is None or resp.status_code != 200:
            body = ""
            try:
                body = (resp.text or "")[:500] if resp is not None else ""
            except Exception:
                pass
            raise RuntimeError(error or f"validate_otp_http_{getattr(resp, 'status_code', 'unknown')}_body={body}")
        step(index, "验证码校验完成")

    def _create_account(self, name: str, birthdate: str, index: int) -> None:
        step(index, "开始创建账号资料")
        headers = self._json_headers(f"{auth_base}/about-you")
        headers["openai-sentinel-token"] = build_sentinel_token(self.session, self.device_id, "oauth_create_account")
        resp, error = request_with_local_retry(self.session, "post", f"{auth_base}/api/accounts/create_account", json={"name": name, "birthdate": birthdate}, headers=headers, verify=False)
        if resp is None or resp.status_code not in (200, 302):
            data = _response_json(resp) if resp is not None else {}
            if data.get("message") == "Failed to create account. Please try again.":
                step(index, "创建账号失败提示: 邮箱域名很可能因滥用被封禁，请更换邮箱域名", "yellow")
            detail = f", detail={json.dumps(data, ensure_ascii=False)}" if data else ""
            raise RuntimeError(error or f"create_account_http_{getattr(resp, 'status_code', 'unknown')}{detail}")
        data = _response_json(resp)
        callback_params = extract_oauth_callback_params_from_url(str(data.get("continue_url") or "").strip())
        self.platform_auth_code = str((callback_params or {}).get("code") or "").strip()
        step(index, "创建账号资料完成")

    def _exchange_registered_tokens(self, index: int) -> dict:
        step(index, "开始换 token")
        tokens = request_platform_oauth_token(self.session, self.platform_auth_code, self.code_verifier)
        if not tokens:
            raise RuntimeError("token换取失败")
        step(index, "token 换取完成")
        return tokens

    def register(self, index: int) -> dict:
        step(index, "开始创建邮箱")
        mailbox = create_mailbox()
        email = str(mailbox.get("address") or "").strip()
        if not email:
            mail_provider.release_mailbox(mailbox)
            raise RuntimeError("邮箱服务未返回 address")
        label = str(mailbox.get("label") or "")
        note_task_facts(
            index,
            email=email,
            mail_domain=_mailbox_domain(email),
            mail_provider=str(mailbox.get("provider") or ""),
            mail_label=label,
        )
        step(index, f"邮箱创建完成[{label}]: {email}")
        try:
            password = _random_password()
            first_name, last_name = _random_name()
            self._platform_authorize(email, index)
            self._register_user(email, password, index)
            self._send_otp(index)
            step(index, "开始等待注册验证码")
            code = wait_for_code(mailbox)
            if not code:
                raise RuntimeError("等待注册验证码超时")
            step(index, f"收到注册验证码: {code}")
            self._validate_otp(code, index)
            self._create_account(f"{first_name} {last_name}", _random_birthdate(), index)
            tokens = self._exchange_registered_tokens(index)
        except Exception as error:
            mail_provider.mark_mailbox_result(mailbox, success=False, error=error)
            raise
        mail_provider.mark_mailbox_result(mailbox, success=True)
        return {
            "email": email,
            "password": password,
            "access_token": str(tokens.get("access_token") or "").strip(),
            "refresh_token": str(tokens.get("refresh_token") or "").strip(),
            "id_token": str(tokens.get("id_token") or "").strip(),
            "source_type": "web",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }


def _forward_child_log(text: str, color: str = "") -> None:
    """子进程的日志只投给 sink（UI 日志面板）。

    控制台那一份由子进程自己的 stderr 打到容器日志里，这里再 log() 一次就重复了。
    """
    sink = register_log_sink
    if sink is None:
        return
    try:
        sink(text, color)
    except Exception:
        pass


def _forward_child_mailbox_result(message: dict) -> None:
    """补记注册结果统计。

    邮箱池状态（used/failed/in_use）子进程已经自己更新过了，这里只喂 sink，
    不能再调一次 mark_mailbox_result。
    """
    sink = mail_provider.mailbox_result_sink
    if sink is None:
        return
    mailbox = message.get("mailbox") if isinstance(message.get("mailbox"), dict) else {}
    try:
        sink(mailbox, success=bool(message.get("success")))
    except Exception:
        pass


def worker(index: int) -> dict:
    """跑一次注册任务。

    注册本身在独立子进程里完成（见 services/register/task_process.py），
    这里只负责收尾：写号、刷额度、记统计。存储后端（json/sqlite/postgres/git）
    必须只由一个进程写，所以持久化留在主进程。
    """
    try:
        return _worker(index)
    finally:
        drop_task_context(index)


def _worker(index: int) -> dict:
    from services.register import task_process

    start = time.time()
    engine = str(config.get("engine") or "playwright").strip()
    step(index, f"任务启动 (引擎: {engine})")
    failure: dict[str, Any] | None = None
    detail: dict[str, Any] = {}
    result: dict[str, Any] = {}
    try:
        outcome = task_process.run_registration_task(
            index,
            {key: config[key] for key in ("mail", "proxy", "total", "threads", "engine", "domain_cooldown")},
            on_log=_forward_child_log,
            on_mailbox_result=_forward_child_mailbox_result,
        )
        if not outcome.get("ok"):
            failure = {"error": str(outcome.get("error") or "注册失败"), "fatal": bool(outcome.get("fatal"))}
            # 子进程带回来的现场（邮箱、停在哪一步、堆栈、过程记录）。
            detail = outcome.get("detail") if isinstance(outcome.get("detail"), dict) else {}
        else:
            result = outcome.get("result") or {}
            access_token = str(result["access_token"])
            account_service.add_account_items([result])
            refresh_result = account_service.refresh_accounts([access_token])
            if refresh_result.get("errors"):
                step(index, f"账号已保存，刷新状态暂未成功，稍后可重试: {refresh_result['errors']}", "yellow")
    except Exception as e:
        message, fatal = _classify_worker_error(e)
        failure = {"error": message, "fatal": fatal}
        detail = failure_detail(index, e)
    cost = time.time() - start
    if failure:
        with stats_lock:
            stats["done"] += 1
            stats["fail"] += 1
        _record_register_failure(index, failure, detail, cost)
        log(f"任务{index} 注册失败，本次耗时{cost:.1f}s，原因: {failure['error']}", "red")
        return {"ok": False, "index": index, "error": failure["error"], "fatal": failure["fatal"]}
    with stats_lock:
        stats["done"] += 1
        stats["success"] += 1
        avg = (time.time() - stats["start_time"]) / stats["success"]
    log(f'{result["email"]} 注册成功，本次耗时{cost:.1f}s，全局平均每个号注册耗时{avg:.1f}s', "green")
    return {"ok": True, "index": index, "result": result}
