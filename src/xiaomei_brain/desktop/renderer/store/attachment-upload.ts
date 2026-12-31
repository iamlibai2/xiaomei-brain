import type { ChatAttachment } from "../types";
import i18n from "../i18n";

type Scope = { agentId: string; sessionId: string };
type Update = (fields: Partial<ChatAttachment>) => void;

const transfers = new Map<string, { cancel: () => void; timer?: number }>();

function put(file: File, grant: { url: string; token: string; attachmentId: string },
             xhr: XMLHttpRequest, update: Update): Promise<number> {
  return new Promise((resolve, reject) => {
    xhr.open("PUT", grant.url);
    xhr.timeout = 60 * 60 * 1000;
    xhr.setRequestHeader("Authorization", "Bearer " + grant.token);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.responseType = "json";
    xhr.upload.onprogress = event => {
      update({ progress: Math.min(99, Math.floor(event.loaded * 100 / file.size)) });
    };
    xhr.onabort = xhr.onerror = xhr.ontimeout = () => reject(new Error(i18n.t("home.uploadFailed")));
    xhr.onload = () => {
      const body = xhr.response;
      if (xhr.status !== 200 || body?.attachment?.id !== grant.attachmentId
          || body.attachment.size !== file.size || !(body.expires_in > 0)) {
        reject(new Error(body?.detail || i18n.t("home.uploadFailed")));
      } else resolve(body.expires_in);
    };
    xhr.send(file);
  });
}

// Only the File and progress belong to the draft. No bearer, URL, or file
// content is serialized into a gateway message or persisted renderer state.
export async function uploadAttachment(scope: Scope, item: ChatAttachment, update: Update) {
  if (transfers.has(item.id)) return;
  const xhr = new XMLHttpRequest();
  let attachmentId: string | undefined;
  const cancel = () => {
    xhr.abort();
    if (attachmentId) {
      void window.gateway.cancelUpload({ ...scope, attachmentId }).catch(() => {});
    }
  };
  const transfer: { cancel: () => void; timer?: number } = { cancel };
  transfers.set(item.id, transfer);
  try {
    const grant = await window.gateway.beginUpload({
      ...scope, name: item.name, size: item.size, mimeType: item.mimeType,
    });
    attachmentId = grant.attachmentId;
    if (transfers.get(item.id) !== transfer) return cancel();
    const ttl = await put(item.file, grant, xhr, update);
    if (transfers.get(item.id) !== transfer) return;
    transfer.timer = window.setTimeout(() => {
      transfers.delete(item.id);
      update({ status: "failed", attachmentId: undefined, error: i18n.t("home.uploadExpired") });
    }, ttl * 1000);
    update({ status: "ready", progress: 100, attachmentId });
  } catch (e) {
    if (transfers.get(item.id) !== transfer) return;
    transfers.delete(item.id);
    cancel();
    update({ status: "failed", error: e instanceof Error ? e.message : String(e) });
  }
}

export function releaseAttachment(id: string, cancel = true) {
  const transfer = transfers.get(id);
  if (!transfer) return;
  transfers.delete(id);
  if (transfer.timer !== undefined) window.clearTimeout(transfer.timer);
  if (cancel) transfer.cancel();
}

export function cancelAllUploads() {
  for (const id of transfers.keys()) releaseAttachment(id);
}
