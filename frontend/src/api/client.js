import { describeApiError } from "../lib/options";

const DEFAULT_API = "http://127.0.0.1:8765";

export function apiBase() {
  return window.readqraft?.apiBase || import.meta.env.VITE_READQRAFT_API || DEFAULT_API;
}

export function apiToken() {
  return window.readqraft?.apiToken || import.meta.env.VITE_READQRAFT_TOKEN || null;
}

// EventSource and <a href> downloads cannot set a header, so the token goes in
// the query string for those two cases only. The API is bound to 127.0.0.1.
export function withToken(path) {
  const token = apiToken();
  if (!token) return path;
  return `${path}${path.includes("?") ? "&" : "?"}token=${encodeURIComponent(token)}`;
}

async function request(path, options = {}) {
  const token = apiToken();
  const headers = { ...(options.headers || {}) };
  if (token) headers["X-ReadQraft-Token"] = token;
  const response = await fetch(`${apiBase()}${path}`, { ...options, headers });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      detail = describeApiError((await response.json()).detail || detail);
    } catch {
      // keep status text
    }
    throw new Error(detail);
  }
  return response.json();
}

// fetch() cannot report upload progress, XMLHttpRequest can.
function upload(path, files, onProgress) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    files.forEach((file) => form.append("files", file));
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${apiBase()}${path}`);
    const token = apiToken();
    if (token) xhr.setRequestHeader("X-ReadQraft-Token", token);
    xhr.upload.onprogress = (event) => event.lengthComputable && onProgress(event.loaded / event.total);
    xhr.onerror = () => reject(new Error("the local backend did not answer."));
    xhr.onload = () => {
      let body = null;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        // handled below
      }
      if (xhr.status >= 200 && xhr.status < 300 && body) resolve(body);
      else reject(new Error(describeApiError(body?.detail || xhr.statusText || "the upload failed.")));
    };
    xhr.send(form);
  });
}

export const api = {
  health: () => request("/api/health"),
  tools: () => request("/api/tools"),
  createProject: () => request("/api/projects", { method: "POST" }),
  uploadFiles: (projectId, files, onProgress) => upload(`/api/projects/${projectId}/files`, files, onProgress),
  files: (projectId) => request(`/api/projects/${projectId}/files`),
  run: (projectId, options) =>
    request(`/api/projects/${projectId}/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(options)
    }),
  job: (jobId) => request(`/api/jobs/${jobId}`),
  cancel: (jobId) => request(`/api/jobs/${jobId}/cancel`, { method: "POST" }),
  results: (projectId) => request(`/api/projects/${projectId}/results`),
  deleteProject: (projectId) => request(`/api/projects/${projectId}`, { method: "DELETE" })
};
