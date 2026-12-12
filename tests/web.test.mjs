import assert from "node:assert/strict";
import { test } from "node:test";

import { LocalSession } from "../web/session.js";

const user = { displayName: "测试用户", secondsBalance: 900 };
const running = { user, usageId: "test-session" };

test("登录、开始、心跳、退出按顺序调用本机接口，退出前停止计时", async (t) => {
  const calls = [];
  const session = new LocalSession(async (path, payload) => {
    calls.push([path, payload]);
    if (path.endsWith("/heartbeat")) return { user: { ...user, secondsBalance: 880 }, active: true };
    return running;
  }, () => {});
  t.after(() => session.clearTimer());
  const credentials = { email: "sample@example.test", password: "test-password" };
  await session.perform("login", credentials);
  await session.perform("start", { kind: "practice" });
  await session.perform("start", { kind: "practice" });
  assert.equal(session.usageId, running.usageId);
  clearTimeout(session.timer);
  await session.heartbeat();
  assert.equal(session.user.secondsBalance, 880);
  await session.perform("logout");
  assert.deepEqual(calls, [
    ["/api/auth/login", credentials],
    ["/api/usage/start", { kind: "practice" }],
    ["/api/usage/heartbeat", { usageId: running.usageId }],
    ["/api/usage/stop", { usageId: running.usageId }],
    ["/api/auth/logout", {}],
  ]);
  assert.equal(session.user, null);
  assert.equal(session.usageId, "");
  assert.equal(session.timer, null);
});

test("已停止的会话忽略迟到的心跳响应", async (t) => {
  let finish;
  const session = new LocalSession(async (path) => {
    if (path.endsWith("/heartbeat")) return new Promise((resolve) => { finish = resolve; });
    return running;
  }, () => {});
  t.after(() => session.clearTimer());
  await session.perform("me");
  await session.perform("start", { kind: "interview" });
  const pending = session.heartbeat();
  await session.perform("stop");
  finish({ active: true, user: { secondsBalance: 1 } });
  await pending;
  assert.equal(session.timer, null);
  assert.equal(session.user.secondsBalance, 900);
});

test("中转站拒绝密钥时保留登录状态，本机登录失效时清理计时", async (t) => {
  const session = new LocalSession(async () => running, () => {});
  t.after(() => session.clearTimer());
  await session.perform("me");
  await session.perform("start", { kind: "interview" });
  session.handleError({ code: "relay_auth" });
  assert.equal(session.usageId, running.usageId);
  session.handleError({ code: "auth_required" });
  assert.equal(session.user, null);
  assert.equal(session.timer, null);
});

test("计时额度用完后不再发送心跳", async (t) => {
  const session = new LocalSession(async (path) => {
    if (path.endsWith("/heartbeat")) return { user: { secondsBalance: 0 }, active: false };
    return running;
  }, () => {});
  t.after(() => session.clearTimer());
  await session.perform("me");
  await session.perform("start", { kind: "interview" });
  await session.heartbeat();
  assert.equal(session.user.secondsBalance, 0);
  assert.equal(session.usageId, "");
  assert.equal(session.timer, null);
});
