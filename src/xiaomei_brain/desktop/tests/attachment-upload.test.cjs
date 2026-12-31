const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const ts = require("typescript");

function compile(name) {
  const js = ts.transpileModule(
    readFileSync(join(__dirname, "../renderer/store", name + ".ts"), "utf8").replaceAll("import.meta.hot", "false"),
    { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, esModuleInterop: true } },
  ).outputText;
  return new Function("require", "exports", "window", "XMLHttpRequest", js);
}

const loadUpload = compile("attachment-upload");
const loadStore = compile("core");
const tick = () => new Promise(setImmediate);
const draft = (id = "one") => ({
  id, name: "货单.pdf", mimeType: "application/pdf", size: 3, file: new File(["abc"], "货单.pdf"),
  kind: "document", status: "uploading", progress: 0,
});

function desktop(t) {
  const calls = [], messages = [], cancelled = [];
  let seq = 0;
  const gateway = {
    async beginUpload() {
      return { attachmentId: "up_" + (++seq), token: "ticket", url: "http://localhost/uploads/up_" + seq };
    },
    async cancelUpload(args) { cancelled.push(args.attachmentId); },
    async sendMessage(args) { messages.push(args); return { result: { accepted: true } }; },
  };
  const win = { gateway, setTimeout, clearTimeout };
  class Request {
    upload = {};
    open(method, url) { assert.equal(method, "PUT"); this.url = url; }
    setRequestHeader() {}
    send(body) { this.body = body; calls.push(this); }
    abort() { this.onabort?.(); }
    finish() {
      this.status = 200;
      this.response = { attachment: { id: this.url.split("/").pop(), size: this.body.size }, expires_in: 3600 };
      this.onload();
    }
  }
  const api = {}, uploads = {};
  const req = id => {
    if (id === "../i18n") return { t: key => key };
    if (id === "./attachment-upload") return uploads;
    return id.startsWith(".") ? {} : require(id);
  };
  loadUpload(req, uploads, win, Request);
  loadStore(req, api, win, Request);
  t.after(uploads.cancelAllUploads);
  const store = api.useCoreStore;
  store.setState({ activeAgentId: "a", activeSessionByAgent: { a: "s" } });
  return { state: store.getState, store, calls, messages, cancelled, gateway,
    pending: () => store.getState().attachmentsByConversation["a\0s"] || [] };
}

test("send waits for completion, retries failed transfers, and sends IDs in selection order", async t => {
  const { state, calls, messages, pending } = desktop(t);
  state().addAttachments([draft(), draft("two")]);
  await tick();
  assert.equal(calls.length, 2);
  calls[0].upload.onprogress({ loaded: 2 });
  assert.equal(pending()[0].progress, 66);
  assert.ok(calls[0].body instanceof File);
  state().sendMessage("hello");
  calls[1].finish();
  calls[0].onerror();
  await tick();
  assert.equal(pending()[0].status, "failed");
  state().sendMessage("hello");
  assert.equal(messages.length, 0);
  state().retryUpload("one");
  await tick();
  calls[2].finish();
  await tick();
  state().sendMessage("hello");
  await tick();
  assert.deepEqual(messages[0].attachmentRefs, ["up_3", "up_2"]);
  assert.equal(messages[0].attachments, undefined);
  assert.equal(pending().length, 0);
});

test("a rejected send restores the original draft and reuses the upload", async t => {
  const { state, calls, pending, gateway } = desktop(t);
  state().addAttachments([draft()]);
  await tick();
  calls[0].finish();
  await tick();
  const send = gateway.sendMessage;
  gateway.sendMessage = async () => ({ result: { accepted: false } });
  state().sendMessage("原始草稿");
  await tick();
  assert.equal(pending()[0].status, "ready");
  assert.equal(state().draftByAgent.a, "原始草稿");
  gateway.sendMessage = send;
  state().sendMessage("原始草稿");
  await tick();
  assert.equal(calls.length, 1);
  assert.equal(pending().length, 0);
});

test("combined limits are 200 MiB normally or 500 MiB with video", async t => {
  const { state, pending } = desktop(t);
  const item = (id, mb, kind) => ({ ...draft(id), size: mb * 1024**2, kind });
  state().addAttachments([1, 2, 3, 4].map(n => item(String(n), 50, "document")));
  assert.equal(pending().length, 4);
  state().addAttachments([draft()]);
  assert.equal(pending().length, 4);
  state().addAttachments([item("five", 200, "video"), item("six", 100, "video")]);
  state().addAttachments([draft()]);
  assert.equal(pending().length, 6);
  await tick();
});

test("cancel during a transfer or before its grant arrives never leaves an attachment", async t => {
  const { state, cancelled, pending, calls } = desktop(t);
  state().addAttachments([draft()]);
  await tick();
  state().removeAttachment("one");
  state().addAttachments([draft("two")]);
  state().removeAttachment("two");
  await tick();
  assert.deepEqual(cancelled, ["up_1", "up_2"]);
  assert.equal(calls.length, 1);
  assert.equal(pending().length, 0);
});

test("session switch cannot attach a late result to another session", async t => {
  const { state, calls, pending, store, cancelled } = desktop(t);
  state().addAttachments([draft()]);
  await tick();
  store.setState({ activeSessionByAgent: { a: "other" } });
  calls[0].finish();
  await tick();
  assert.equal(pending()[0].attachmentId, "up_1");
  assert.equal(state().attachmentsByConversation["a\0other"], undefined);
  state().resetIdentityState();
  assert.equal(pending().length, 0);
  assert.deepEqual(cancelled, ["up_1"]);
});
