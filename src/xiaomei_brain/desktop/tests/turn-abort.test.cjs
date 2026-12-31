const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const ts = require("typescript");

// Run the renderer's actual store and event handlers, without Electron or a live Agent.
const code = ts.transpileModule(
  readFileSync(join(__dirname, "../renderer/store/core.ts"), "utf8").replaceAll("import.meta.hot", "false"),
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, esModuleInterop: true } },
).outputText;
const loadStore = new Function("require", "exports", "window", code);
const target = { agentId: "a", sessionId: "s", turnId: "t" };
const tool = { name: "powershell", tool_call_id: "call" };

function desktop(t, abort = async () => ({ result: { aborted: true } }), sendMessage) {
  const calls = [];
  let receive;
  const api = {};
  const noop = () => {};
  loadStore((id) => {
    if (id === "../i18n") return { t: key => key };
    return id.startsWith(".") ? {} : require(id);
  }, api, {
    setTimeout, clearTimeout,
    notifications: { onSelect: () => noop },
    gateway: {
      sendMessage,
      onEvent(cb) { receive = cb; return noop; },
      abortMessage(args) { calls.push(args); return abort(); },
    },
  });
  const store = api.useCoreStore;
  store.setState({
    activeAgentId: "a", activeSessionByAgent: { a: "s" },
    refreshActivities: noop, refreshArtifacts: noop, refreshPersonMemories: noop, refreshAgentState: noop,
  });
  t.after(api.initGatewayEvents());
  const emit = (event, data = {}) => receive({
    agentId: "a", event, data: { session_id: "s", turn_id: "t", ...data },
  });
  return { store, emit, calls, stop: () => store.getState().abortMessage(),
    run: () => store.getState().sendingByConversation["a\0s"] };
}

test("can stop while a tool runs after the last text bubble finished streaming", async t => {
  const { store, emit, calls, stop, run } = desktop(t);
  emit("message.start");
  emit("message.delta", { text: "开始处理" });
  emit("tool.start", tool);
  assert.ok(store.getState().messagesByAgent.a.every(m => !m.streaming && !m.responsePhase));
  await Promise.all([stop(), stop()]);
  assert.deepEqual(calls, [target]);
  assert.equal(run().aborting, true);
  emit("tool.complete", tool);
  emit("message.complete", { status: "interrupted" });
  assert.equal(run(), undefined);
  assert.equal(store.getState().sendingByAgent.a, false);
});

test("resuming a tool-only turn restores the target without a streaming bubble", async t => {
  const { emit, calls, stop } = desktop(t);
  emit("stream.resynced", { turn_id: "", resume: { state: "running",
    inflight: { turn_id: "restored", items: [{ type: "tool", id: "call", name: tool.name, status: "running" }] },
  } });
  await stop();
  assert.deepEqual(calls, [{ ...target, turnId: "restored" }]);
});

test("a late abort reply or completion cannot end another session or a newer turn", async t => {
  let reply;
  const { store, emit, calls, stop, run } = desktop(t, () => new Promise(resolve => { reply = resolve; }));
  emit("message.start");
  emit("message.start", { session_id: "other", turn_id: "background" });
  const request = stop();
  emit("message.start", { turn_id: "next" });
  reply({ result: { aborted: false, reason: "turn_mismatch", active_turn_id: "next" } });
  await request;
  emit("message.complete", { status: "interrupted" });
  assert.deepEqual(calls, [target]);
  assert.deepEqual(run(), { turnId: "next" });
  assert.equal(store.getState().sendingByConversation["a\0other"].turnId, "background");
});

test("rejected or failed stops are visible, retryable and never retargeted", async t => {
  let attempt = 0;
  const { emit, calls, stop, run } = desktop(t, async () => {
    if (attempt++) throw new Error("disconnected");
    return { result: { aborted: false, reason: "turn_mismatch", active_turn_id: "another" } };
  });
  emit("message.start");
  emit("tool.start", tool);
  emit("tool.complete", tool);
  await stop();
  assert.equal(run().abortError, "home.abortRejected");
  await stop();
  assert.equal(run().abortError, "home.abortFailed");
  assert.equal(run().aborting, false);
  assert.deepEqual(calls, [target, target]);
});

test("a failed follow-up message preserves the running turn's stop button", async t => {
  const { store, emit, calls, stop } = desktop(t, undefined, async () => ({ error: { message: "not accepted" } }));
  emit("message.start");
  store.getState().sendMessage("补充说明");
  await new Promise(setImmediate);
  assert.equal(store.getState().messagesByAgent.a.at(-1).content, "Error: not accepted");
  await stop();
  assert.deepEqual(calls, [target]);
});

test("a queued message ID is not an active turn, even when its pending bubble is streaming", async t => {
  const { store, emit, calls, stop, run } = desktop(t, undefined, async () => ({
    result: { accepted: true, status: "queued", turn_id: "queued", deferred: true },
  }));
  store.getState().sendMessage("等待执行");
  await new Promise(setImmediate);
  await stop();
  assert.equal(run().abortError, "home.abortPending");
  assert.deepEqual(calls, []);
  emit("message.start", { turn_id: "queued" });
  assert.equal(run().abortError, undefined);
  await stop();
  assert.deepEqual(calls, [{ ...target, turnId: "queued" }]);
});
