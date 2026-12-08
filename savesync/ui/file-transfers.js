"use strict";

const fileDialog = $("files-dialog");
const fileApi = (action, data = {}) => api("file-transfer/" + action, data);
let fileTimer;
let filePending = false;
let fileReceiving = false;
let fileOffersKey;
let fileJobKey;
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
    row.append(description, button(label, () => action(item.id)));
    container.append(row);
  }
}

function renderIncoming() {
  const list = $("files-incoming");
  fileRows(list, incomingFiles, "Download", (id) => fileAction("download", {
    id, destination: $("files-destination").value,
  }));
  if (!incomingFiles.length) list.append(element("p", "The sender hasn’t shared any files yet.", "hint"));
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
    fileRows($("files-offers"), status.files, "Remove share", (id) => fileAction("remove", { id }));
  }
  $("files-connect").hidden = status.connected;
  $("files-connected").hidden = !status.connected;
  $("files-reconnect").hidden = !status.remembered;
  const destination = $("files-destination");
  if (!destination.value && !destination.dataset.initialized) {
    destination.value = status.destination;
    destination.dataset.initialized = "true";
  }

  const job = status.job;
  const progress = $("files-progress");
  progress.hidden = !job.running;
  const meter = progress.querySelector("progress");
  if (job.running) {
    $("files-progress-label").textContent = job.label + (job.total
      ? " · " + formatBytes(job.done) + " / " + formatBytes(job.total) : "…");
    meter.removeAttribute("value");
    if (job.total) {
      meter.max = job.total;
      meter.value = job.done;
    }
  }
  const jobKey = JSON.stringify(job);
  if (jobKey !== fileJobKey && (job.error || job.message)) fileNotice(job.error || job.message, Boolean(job.error));
  fileJobKey = jobKey;
  for (const node of fileDialog.querySelectorAll("#files-share button[type=submit], #files-stop, #files-incoming button")) {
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
  if (filePending) return;
  filePending = true;
  fileNotice("");
  try {
    const result = await fileApi(action, data);
    if (action === "connect" || action === "catalog") {
      incomingFiles = result.files;
      renderIncoming();
      if (action === "connect") $("files-connect").elements.code.value = "";
      renderFileStatus(await fileApi("status"));
    } else {
      if (action === "disconnect") incomingFiles = [];
      renderFileStatus(result);
    }
  } catch (error) {
    fileNotice(error.message, true);
  } finally {
    filePending = false;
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
for (const [id, action] of [["files-stop", "stop"], ["files-disconnect", "disconnect"], ["files-refresh", "catalog"]]) {
  $(id).addEventListener("click", () => fileAction(action));
}
$("files-find").addEventListener("click", findFileSenders);
$("files-reconnect").addEventListener("click", () => fileAction("connect", { remembered: true }));
$("files-browse-file").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-share").elements.path, "file"));
$("files-browse-folder").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-share").elements.path, "directory"));
$("files-browse-destination").addEventListener("click", (event) =>
  chooseFilePath(event.currentTarget, $("files-destination"), "directory"));
