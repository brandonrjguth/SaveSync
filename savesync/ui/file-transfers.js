"use strict";

const fileDialog = $("files-dialog");
const fileApi = (action, data = {}) => api("file-transfer/" + action, data);
let fileTimer;
let filePending = false;
let fileReceiving = false;
let fileOffersKey;
let fileJobKey;
let fileQueue = [];
let incomingFiles = [];

function fileNotice(message, error = false) {
  const node = $("files-message");
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle("form-error", error);
}

function fileRows(container, entries, label, action) {
  container.replaceChildren();
  for (const item of entries) {
    const row = element("div", "", "version");
    const description = element("div");
    description.append(element("strong", item.title),
      element("small", (item.kind === "directory" ? "Folder" : "File") + " · " + formatBytes(item.bytes)));
    row.append(description, button(label, () => action(item)));
    container.append(row);
  }
}

function renderSendingProgress(container, list, transfers) {
  const items = transfers || [];
  container.hidden = !items.length;
  list.replaceChildren();
  for (const item of items) {
    const card = element("div", "", "progress-card");
    const row = element("div", "", "progress-row");
    const label = item.active
      ? "Sending " + item.title + (item.total ? " · " + formatBytes(item.done) + " / " + formatBytes(item.total) : "…")
      : "Sent " + item.title;
    row.append(element("strong", label));
    if (item.total) {
      const pct = Math.min(100, Math.round((item.done / item.total) * 100));
      row.append(element("small", pct + "%", "hint"));
    }
    card.append(row);
    const meter = document.createElement("progress");
    if (item.total) {
      meter.max = item.total;
      meter.value = item.done;
    } else if (!item.active) {
      meter.max = 1;
      meter.value = 1;
    }
    card.append(meter);
    list.append(card);
  }
}

function renderQueue(queue) {
  fileQueue = queue || [];
  const section = $("files-queue-section");
  const list = $("files-queue-list");
  const clearBtn = $("files-queue-clear");
  section.hidden = !fileQueue.length;
  const hasFinished = fileQueue.some((item) => item.status === "done" || item.status === "error" || item.status === "cancelled");
  clearBtn.hidden = !hasFinished;
  list.replaceChildren();
  for (const item of fileQueue) {
    const card = element("div", "", "queue-item");
    const header = element("div", "", "version");
    const info = element("div");
    info.append(element("strong", item.title));
    let statusText = "";
    let statusClass = "";
    if (item.status === "queued") {
      statusText = "Queued" + (item.bytes ? " · " + formatBytes(item.bytes) : "");
    } else if (item.status === "downloading") {
      const pct = item.total ? " (" + Math.min(100, Math.round((item.done / item.total) * 100)) + "%)" : "";
      statusText = "Downloading" + (item.total
        ? " · " + formatBytes(item.done) + " / " + formatBytes(item.total) + pct
        : "…");
    } else if (item.status === "done") {
      statusText = "Downloaded to " + (item.target || item.destination);
      statusClass = "queue-status-done";
    } else if (item.status === "cancelled") {
      statusText = "Cancelled";
    } else {
      statusText = item.error || "Download failed";
      statusClass = "queue-status-error";
    }
    const statusLine = element("small", statusText, statusClass);
    info.append(statusLine);
    if (item.status === "queued" || item.status === "downloading") {
      info.append(element("small", "To: " + item.destination, "queue-item-dest"));
    }
    header.append(info);
    if (item.status === "queued" || item.status === "downloading") {
      header.append(button(item.status === "downloading" ? "Cancel" : "Remove",
        () => fileAction("queue_remove", { qid: item.qid })));
    }
    card.append(header);
    if (item.status === "downloading") {
      const meter = document.createElement("progress");
      if (item.total) {
        meter.max = item.total;
        meter.value = item.done;
      }
      card.append(meter);
    }
    list.append(card);
  }
}

function renderIncoming() {
  const list = $("files-incoming");
  const hasQueue = fileQueue.some((item) => item.status === "queued" || item.status === "downloading");
  const btnLabel = hasQueue ? "Queue" : "Download";
  fileRows(list, incomingFiles, btnLabel, (item) => fileAction("download", {
    id: item.id,
    title: item.title,
    kind: item.kind,
    bytes: item.bytes,
    destination: $("files-destination").value,
  }));
  $("files-queue-all").hidden = incomingFiles.length < 2;
  if (!incomingFiles.length) list.append(element("p", "The sender hasn’t shared any files yet.", "hint"));
}

async function queueAllIncoming() {
  const destination = $("files-destination").value;
  if (!incomingFiles.length || filePending) return;
  filePending = true;
  fileNotice("");
  try {
    let lastStatus;
    for (const item of incomingFiles) {
      lastStatus = await fileApi("download", {
        id: item.id,
        title: item.title,
        kind: item.kind,
        bytes: item.bytes,
        destination,
      });
    }
    if (lastStatus) renderFileStatus(lastStatus);
    fileNotice("Queued " + incomingFiles.length + " items.");
  } catch (error) {
    fileNotice(error.message, true);
  } finally {
    filePending = false;
  }
}

function renderFileStatus(status) {
  const sharing = Boolean(status.code);
  $("files-start").hidden = sharing;
  $("files-sharing").hidden = !sharing;
  $("files-code").textContent = status.code;
  $("files-sender-address").textContent = status.address;
  $("files-locked").hidden = !status.locked;
  const address = $("files-start").elements.address;
  replaceOptions($("files-addresses"), status.addresses.map((ip) => [ip, ip]));
  if (!address.value && status.addresses.length) address.value = status.addresses[0];
  const offersKey = JSON.stringify(status.files);
  if (fileOffersKey !== offersKey) {
    fileOffersKey = offersKey;
    fileRows($("files-offers"), status.files, "Remove share", (item) => fileAction("remove", { id: item.id }));
  }
  renderSendingProgress($("files-sending"), $("files-sending-list"), status.transfers);
  $("files-connect").hidden = status.connected;
  $("files-connected").hidden = !status.connected;
  $("files-reconnect").hidden = !status.remembered;
  const destination = $("files-destination");
  if (!destination.value && !destination.dataset.initialized) {
    destination.value = status.destination;
    destination.dataset.initialized = "true";
  }

  const wasActive = fileQueue.some((item) => item.status === "queued" || item.status === "downloading");
  renderQueue(status.queue);
  const nowActive = fileQueue.some((item) => item.status === "queued" || item.status === "downloading");
  if (status.connected && wasActive !== nowActive) {
    renderIncoming();
  }

  const job = status.job || {};
  const progress = $("files-progress");
  progress.hidden = !job.running;
  const meter = progress.querySelector("progress");
  if (job.running) {
    let text = job.label;
    if (job.detail) {
      text += " · " + job.detail;
    } else if (job.total) {
      const pct = Math.min(100, Math.round((job.done / job.total) * 100));
      text += " · " + formatBytes(job.done) + " / " + formatBytes(job.total) + " (" + pct + "%)";
    } else {
      text += "…";
    }
    $("files-progress-label").textContent = text;
    meter.removeAttribute("value");
    if (job.total) {
      meter.max = job.total;
      meter.value = job.done;
    }
  }
  const jobKey = JSON.stringify(job);
  if (jobKey !== fileJobKey && (job.error || job.message)) fileNotice(job.error || job.message, Boolean(job.error));
  fileJobKey = jobKey;
  for (const node of fileDialog.querySelectorAll("#files-share button[type=submit]")) {
    node.disabled = Boolean(job.running);
  }
}

async function refreshFileStatus() {
  if (fileDialog.open && !filePending) {
    try {
      const status = await fileApi("status");
      if (!filePending && fileDialog.open) renderFileStatus(status);
    } catch (error) {
      if (fileDialog.open) fileNotice(error.message, true);
    }
  }
}

async function fileAction(action, data = {}) {
  if (filePending && action !== "cancel" && action !== "queue_remove") return;
  const lock = action !== "cancel" && action !== "queue_remove";
  if (lock) filePending = true;
  if (action !== "queue_remove" && action !== "queue_clear") fileNotice("");
  try {
    const result = await fileApi(action, data);
    if (action === "connect" || action === "catalog") {
      incomingFiles = result.files;
      renderIncoming();
      if (action === "connect") $("files-connect").elements.code.value = "";
      renderFileStatus(await fileApi("status"));
    } else {
      if (action === "disconnect") {
        incomingFiles = [];
        $("files-queue-all").hidden = true;
      }
      renderFileStatus(result);
      if (action === "download") {
        renderIncoming();
      }
    }
  } catch (error) {
    fileNotice(error.message, true);
  } finally {
    if (lock) filePending = false;
  }
}

async function findFileSenders() {
  if (filePending) return;
  filePending = true;
  const control = $("files-find");
  control.disabled = true;
  fileNotice("Looking for senders…");
  try {
    const { hosts } = await fileApi("discover");
    replaceOptions($("files-connect").elements.host, hosts.map((host) => [host.address, host.name + " · " + host.address]));
    $("files-host-picker").hidden = !hosts.length;
    fileNotice(hosts.length ? "" : "Start sharing on the sender, or enter its IP address.");
  } catch (error) {
    fileNotice(error.message, true);
  } finally {
    filePending = false;
    control.disabled = false;
  }
}

async function chooseFilePath(control, input, kind) {
  if (filePending) return;
  filePending = true;
  control.disabled = true;
  fileNotice("");
  try {
    const { path } = await fileApi("browse", { path: input.value, kind });
    if (path) input.value = path;
  } catch (error) {
    fileNotice(error.message, true);
  } finally {
    filePending = false;
    control.disabled = false;
  }
}

function showFileDirection(receive) {
  fileReceiving = receive;
  $("files-send").hidden = receive;
  $("files-receive").hidden = !receive;
  $("files-send-tab").setAttribute("aria-pressed", String(!receive));
  $("files-receive-tab").setAttribute("aria-pressed", String(receive));
}

$("files-button").addEventListener("click", () => {
  fileNotice("");
  fileJobKey = undefined;
  fileDialog.showModal();
  showFileDirection(fileReceiving);
  void refreshFileStatus();
  fileTimer = setInterval(refreshFileStatus, 1000);
});
fileDialog.addEventListener("close", () => clearInterval(fileTimer));
$("files-send-tab").addEventListener("click", () => showFileDirection(false));
$("files-receive-tab").addEventListener("click", () => showFileDirection(true));

for (const [id, action] of [["files-start", "start"], ["files-share", "share"], ["files-connect", "connect"]]) {
  $(id).addEventListener("submit", (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    if (action === "connect") data.address = data.address.trim() || data.host;
    void fileAction(action, data);
  });
}
for (const [id, action] of [
  ["files-stop", "stop"],
  ["files-cancel", "cancel"],
  ["files-disconnect", "disconnect"],
  ["files-refresh", "catalog"],
  ["files-queue-clear", "queue_clear"],
]) {
  $(id).addEventListener("click", () => fileAction(action));
}
$("files-queue-all").addEventListener("click", queueAllIncoming);
$("files-find").addEventListener("click", findFileSenders);
$("files-reconnect").addEventListener("click", () => fileAction("connect", { remembered: true }));
$("files-browse-file").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-share").elements.path, "file"));
$("files-browse-folder").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-share").elements.path, "directory"));
$("files-browse-destination").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-destination"), "directory"));
