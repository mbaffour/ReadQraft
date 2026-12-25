// Which links the app may open, and how. No Electron in here, so it can be
// tested with plain Node (desktop/tests).

/** "report", "download", "external" or "blocked" for a link clicked in the app. */
function classifyLink(url, apiOrigin) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return "blocked";
  }
  if (parsed.origin === apiOrigin) {
    if (/^\/api\/projects\/[^/]+\/reports\//.test(parsed.pathname)) return "report";
    if (/^\/api\/projects\/[^/]+\/(files\/|download$)/.test(parsed.pathname)) return "download";
    return "blocked";
  }
  // Another address on this computer is never opened from a report.
  if (["127.0.0.1", "localhost", "[::1]"].includes(parsed.hostname)) return "blocked";
  // A link that carries the API token must not leave the app.
  if (parsed.searchParams.has("token")) return "blocked";
  return parsed.protocol === "https:" || parsed.protocol === "http:" ? "external" : "blocked";
}

/** Project ids as the backend makes them; anything else is not turned into a path. */
function isProjectId(value) {
  return typeof value === "string" && /^rq_[0-9a-f]{12}$/.test(value);
}

module.exports = { classifyLink, isProjectId };
