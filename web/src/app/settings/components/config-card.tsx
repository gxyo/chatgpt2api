"use client";

import { Ban, LoaderCircle, PlugZap, Save } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { testProxy, type ProxyTestResult } from "@/lib/api";

import { useSettingsStore } from "../store";

export function ConfigCard() {
  const [isTestingProxy, setIsTestingProxy] = useState(false);
  const [proxyTestResult, setProxyTestResult] = useState<ProxyTestResult | null>(null);
  const logLevelOptions = ["debug", "info", "warning", "error"];
  const config = useSettingsStore((state) => state.config);
  const isLoadingConfig = useSettingsStore((state) => state.isLoadingConfig);
  const isSavingConfig = useSettingsStore((state) => state.isSavingConfig);
  const setRefreshAccountIntervalMinute = useSettingsStore((state) => state.setRefreshAccountIntervalMinute);
  const setRefreshAllAccountsIntervalMinute = useSettingsStore((state) => state.setRefreshAllAccountsIntervalMinute);
  const setImagePollTimeoutSecs = useSettingsStore((state) => state.setImagePollTimeoutSecs);
  const setImageStreamWaitSecs = useSettingsStore((state) => state.setImageStreamWaitSecs);
  const setImageRetryExtensionSecs = useSettingsStore((state) => state.setImageRetryExtensionSecs);
  const setImageGenerationRetryCount = useSettingsStore((state) => state.setImageGenerationRetryCount);
  const setImageMaxN = useSettingsStore((state) => state.setImageMaxN);
  const setImageAccountConcurrency = useSettingsStore((state) => state.setImageAccountConcurrency);
  const setImageQuotaErrorMessage = useSettingsStore((state) => state.setImageQuotaErrorMessage);
  const setImageUnsupportedResponseMessage = useSettingsStore((state) => state.setImageUnsupportedResponseMessage);
  const setAutoRemoveInvalidAccounts = useSettingsStore((state) => state.setAutoRemoveInvalidAccounts);
  const setAutoRemoveRateLimitedAccounts = useSettingsStore((state) => state.setAutoRemoveRateLimitedAccounts);
  const setLogLevel = useSettingsStore((state) => state.setLogLevel);
  const setProxy = useSettingsStore((state) => state.setProxy);
  const setBaseUrl = useSettingsStore((state) => state.setBaseUrl);
  const saveConfig = useSettingsStore((state) => state.saveConfig);

  const handleTestProxy = async () => {
    const candidate = String(config?.proxy || "").trim();
    if (!candidate) {
      toast.error("请先填写代理地址");
      return;
    }
    setIsTestingProxy(true);
    setProxyTestResult(null);
    try {
      const data = await testProxy(candidate);
      setProxyTestResult(data.result);
      if (data.result.ok) {
        toast.success(`代理可用（${data.result.latency_ms} ms，HTTP ${data.result.status}）`);
      } else {
        toast.error(`代理不可用：${data.result.error ?? "未知错误"}`);
      }
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "测试代理失败");
    } finally {
      setIsTestingProxy(false);
    }
  };

  if (isLoadingConfig) {
    return (
      <Card>
        <CardContent className="flex items-center justify-center p-10">
          <LoaderCircle className="size-5 animate-spin text-neutral-400" />
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      {/* 保存按钮固定在右下角，只在底部留出按钮高度，不再为侧边按钮预留一列右侧空白。 */}
      <CardContent className="space-y-4 p-6 pb-24">
        <div className="rounded-xl border border-neutral-200 bg-neutral-50 px-4 py-3 text-sm leading-6 text-neutral-600">
          管理员登录密钥继续从部署配置读取，不再在此页面展示；如需分发给其他人，请在下方创建普通用户密钥。
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">图片轮询超时</label>
            <Input
              value={String(config?.image_poll_timeout_secs || "")}
              onChange={(event) => setImagePollTimeoutSecs(event.target.value)}
              placeholder="120"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">单位秒，整个生图请求的总预算（含上传、生成、轮询、下载）。</p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">SSE 等图上限</label>
            <Input
              value={String(config?.image_stream_wait_secs ?? "")}
              onChange={(event) => setImageStreamWaitSecs(event.target.value)}
              placeholder="40"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">
              单位秒，读上游 SSE 等图的最长时间；超过后改为轮询对话结果，避免把整份预算耗在不下图的流上。建议 30-40。
            </p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">换号重试预算</label>
            <Input
              value={String(config?.image_retry_extension_secs ?? "")}
              onChange={(event) => setImageRetryExtensionSecs(event.target.value)}
              placeholder="30"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">
              换号重试时最多额外续的秒数（整个请求只续一次）；填 0 表示不续。
            </p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">生成失败重试次数</label>
            <Input
              value={config?.image_generation_retry_count ? String(config.image_generation_retry_count) : ""}
              onChange={(event) => setImageGenerationRetryCount(event.target.value)}
              placeholder="留空不重试"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs leading-5 text-neutral-500">
              生图失败时切换账号重新生成的次数；留空表示不重试。仅对「本次生图失败，请重试」「upstream authentication token is invalid」「当前生图任务处理超时」生效，内容违规不重试。
            </p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">单次最多生成张数</label>
            <Input
              value={String(config?.image_max_n || "")}
              onChange={(event) => setImageMaxN(event.target.value)}
              placeholder="4"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">
              客户端请求里 n 的上限，1-10，默认 4；超过会返回 400 并记入调用日志。
            </p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">单账号图片并发</label>
            <Input
              value={String(config?.image_account_concurrency || "")}
              onChange={(event) => setImageAccountConcurrency(event.target.value)}
              placeholder="1"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">限制每个账号同时处理的图片请求数量，默认 3。</p>
          </div>
          <div className="space-y-2 md:col-span-2">
            <label className="flex items-center gap-2 text-sm text-neutral-700">
              <Ban className="size-4 text-neutral-500" />
              无可用生图额度提示语
            </label>
            <Input
              value={String(config?.image_quota_error_message || "")}
              onChange={(event) => setImageQuotaErrorMessage(event.target.value)}
              placeholder="留空返回 no available image quota"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs leading-5 text-neutral-500">
              号池里没有可用的生图额度时，把 no available image quota 换成这里填写的文字，例如「请联系管理员补号」；留空则原样返回 no available image quota。
            </p>
          </div>
          <div className="space-y-2 md:col-span-2">
            <label className="flex items-center gap-2 text-sm text-neutral-700">
              <Ban className="size-4 text-neutral-500" />
              不支持的应用响应提示语
            </label>
            <Input
              value={String(config?.image_unsupported_response_message || "")}
              onChange={(event) => setImageUnsupportedResponseMessage(event.target.value)}
              placeholder="留空使用默认文案"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs leading-5 text-neutral-500">
              上游没有生成图片、而是回了 ChatGPT 应用/文本响应（例如 Create Pet 的 DIL/Library，或免费号只能整理提示词）时，返回给用户的文案；留空使用「上游返回了不支持的应用响应（没有生成图片文件）」。这类请求在日志和统计里单独记「不支持的应用响应」，不计入失败。
            </p>
          </div>
          <div className="space-y-2">
            <label className="flex items-center gap-3 rounded-xl border border-neutral-200 bg-white px-4 py-3 text-sm text-neutral-700">
              <Checkbox
                checked={Boolean(config?.auto_remove_invalid_accounts)}
                onCheckedChange={(checked) => setAutoRemoveInvalidAccounts(Boolean(checked))}
              />
              自动移除异常账号
            </label>
            <p className="text-xs leading-5 text-neutral-500">
              定时巡检、导入账号、实际请求和「一键刷新」中发现 token 失效时：勾选则直接从号池删除；不勾选则保留账号并标记为「异常」、额度清零，方便排查或重新登录。
            </p>
          </div>
          <div className="space-y-2">
            <label className="flex items-center gap-3 rounded-xl border border-neutral-200 bg-white px-4 py-3 text-sm text-neutral-700">
              <Checkbox
                checked={Boolean(config?.auto_remove_rate_limited_accounts)}
                onCheckedChange={(checked) => setAutoRemoveRateLimitedAccounts(Boolean(checked))}
              />
              自动移除限流账号
            </label>
            <p className="text-xs leading-5 text-neutral-500">
              定时巡检、实际请求和「一键刷新」中发现生图额度用完（状态变为「限流」）时：勾选则直接从号池删除；不勾选则保留并显示「限流」，等上游额度恢复后可自动转回「正常」。
            </p>
          </div>
          <div className="space-y-3 rounded-xl border border-neutral-200 bg-white px-4 py-3">
            <div>
              <label className="text-sm text-neutral-700">控制台日志级别</label>
              <p className="mt-1 text-xs text-neutral-500">不选择时使用默认 info / warning / error。</p>
            </div>
            <div className="grid grid-cols-2 gap-2">
              {logLevelOptions.map((level) => (
                <label key={level} className="flex items-center gap-2 text-sm capitalize text-neutral-700">
                  <Checkbox
                    checked={Boolean(config?.log_levels?.includes(level))}
                    onCheckedChange={(checked) => setLogLevel(level, Boolean(checked))}
                  />
                  {level}
                </label>
              ))}
            </div>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">限流账号检查间隔</label>
            <Input
              value={config?.refresh_account_interval_minute == null ? "" : String(config.refresh_account_interval_minute)}
              onChange={(event) => setRefreshAccountIntervalMinute(event.target.value)}
              placeholder="留空关闭"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">单位分钟，留空表示不启用。</p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">全部账号刷新间隔</label>
            <Input
              value={config?.refresh_all_accounts_interval_minute == null ? "" : String(config.refresh_all_accounts_interval_minute)}
              onChange={(event) => setRefreshAllAccountsIntervalMinute(event.target.value)}
              placeholder="留空关闭"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">单位分钟，自动刷新所有非禁用账号；留空表示不启用。</p>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">全局代理</label>
            <Input
              value={String(config?.proxy || "")}
              onChange={(event) => {
                setProxy(event.target.value);
                setProxyTestResult(null);
              }}
              placeholder="http://127.0.0.1:7890"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs leading-5 text-neutral-500">
              留空表示不使用代理。支持协议://账号:密码@主机:端口，也可直接粘贴代理商的 主机:端口:账号:密码；示例 http://user:pass@127.0.0.1:7890、127.0.0.1:7890:user:pass。账号密码含 @/: 等特殊字符时需 URL 编码。
            </p>
            {proxyTestResult ? (
              <div
                className={`rounded-xl border px-3 py-2 text-xs leading-6 ${
                  proxyTestResult.ok
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                    : "border-rose-200 bg-rose-50 text-rose-800"
                }`}
              >
                {proxyTestResult.ok
                  ? `代理可用：HTTP ${proxyTestResult.status}，用时 ${proxyTestResult.latency_ms} ms`
                  : `代理不可用：${proxyTestResult.error ?? "未知错误"}（用时 ${proxyTestResult.latency_ms} ms）`}
              </div>
            ) : null}
            <div className="flex justify-end">
              <Button
                type="button"
                variant="outline"
                className="h-9 rounded-xl border-neutral-200 bg-white px-4 text-neutral-700"
                onClick={() => void handleTestProxy()}
                disabled={isTestingProxy}
              >
                {isTestingProxy ? <LoaderCircle className="size-4 animate-spin" /> : <PlugZap className="size-4" />}
                测试代理
              </Button>
            </div>
          </div>
          <div className="space-y-2">
            <label className="text-sm text-neutral-700">图片访问地址</label>
            <Input
              value={String(config?.base_url || "")}
              onChange={(event) => setBaseUrl(event.target.value)}
              placeholder="https://example.com"
              className="h-10 rounded-xl border-neutral-200 bg-white"
            />
            <p className="text-xs text-neutral-500">用于生成图片结果的访问前缀地址。</p>
          </div>
        </div>

      </CardContent>
      <div className="fixed right-4 bottom-4 z-40">
        <Button
          className="h-12 rounded-2xl bg-brand px-4 text-white shadow-xl shadow-neutral-950/20 hover:bg-brand/90 focus-visible:ring-2 focus-visible:ring-neutral-900/30 sm:px-5 dark:bg-neutral-100 dark:text-neutral-900 dark:shadow-black/30 dark:hover:bg-white"
          onClick={() => void saveConfig()}
          disabled={isSavingConfig}
          aria-label="保存基础配置"
          title="保存基础配置"
        >
          {isSavingConfig ? <LoaderCircle className="size-4 animate-spin" /> : <Save className="size-4" />}
          保存
        </Button>
      </div>
    </Card>
  );
}
