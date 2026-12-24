const { contextBridge, ipcRenderer } = require("electron");

const apiArg = process.argv.find((arg) => arg.startsWith("--readqraft-api="));
const apiBase = apiArg ? apiArg.split("=")[1] : "http://127.0.0.1:8765";
const tokenArg = process.argv.find((arg) => arg.startsWith("--readqraft-token="));
const apiToken = tokenArg ? tokenArg.slice("--readqraft-token=".length) : null;

contextBridge.exposeInMainWorld("readqraft", {
  apiBase,
  apiToken,
  showProjectFolder: (projectId) => ipcRenderer.invoke("readqraft:show-project-folder", projectId)
});
