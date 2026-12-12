// 本机账号与计时共用同一个会话。账号凭据由服务端通过 HttpOnly Cookie 管理。
export class LocalSession {
  constructor(request, notify) {
    this.request = request;
    this.notify = notify;
    this.user = null;
    this.usageId = "";
    this.busy = false;
    this.timer = null;
  }

  async perform(action, payload) {
    if (this.busy) return;
    this.busy = true;
    this.notify();
    try {
      if (action === "logout" || action === "stop") {
        if (this.usageId) {
          const result = await this.request("/api/usage/stop", { usageId: this.usageId });
          this.user = result.user;
          this.clearTimer();
        }
        if (action === "logout") {
          await this.request("/api/auth/logout", {});
          this.user = null;
        }
      } else if (action === "start") {
        if (!this.user || this.usageId) return;
        const result = await this.request("/api/usage/start", payload);
        this.user = result.user;
        this.usageId = result.usageId;
        this.scheduleHeartbeat();
      } else {
        const result = await this.request("/api/auth/" + action, payload);
        this.user = result.user;
      }
    } catch (error) {
      this.handleError(error);
      throw error;
    } finally {
      this.busy = false;
      this.notify();
    }
  }

  handleError(error) {
    if (error.code === "auth_required") this.user = null;
    if (error.code === "insufficient_minutes" && this.user) this.user.secondsBalance = 0;
    if (["auth_required", "usage_required", "usage_not_found", "insufficient_minutes"].includes(error.code)) {
      this.clearTimer();
      this.notify(error.message);
    }
  }

  clearTimer() {
    clearTimeout(this.timer);
    this.timer = null;
    this.usageId = "";
  }

  scheduleHeartbeat() {
    this.timer = setTimeout(() => this.heartbeat(), 20000);
  }

  async heartbeat() {
    const usageId = this.usageId;
    if (!usageId) return;
    try {
      const result = await this.request("/api/usage/heartbeat", { usageId });
      // 等待响应时可能已经停止或切换了会话。
      if (this.usageId !== usageId) return;
      this.user = result.user;
      if (result.active) this.scheduleHeartbeat();
      else this.clearTimer();
      this.notify(result.active ? "" : "计时已结束，请查看剩余时长。");
    } catch (error) {
      if (this.usageId !== usageId) return;
      this.handleError(error);
      if (this.usageId) {
        this.scheduleHeartbeat();
        this.notify("未能更新计时，将自动重试。");
      }
    }
  }
}
