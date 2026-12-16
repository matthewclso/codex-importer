// Runs in the extension's isolated world in the tab the user explicitly chose.
// Keep the allowed methods, origin and paths here, independent of the terminal.
async function readClaude(kind, org, id, cursor, archived) {
  if (location.origin !== "https://claude.ai" || !/^\/code(?:\/|$)/.test(location.pathname))
    return {error: "Open the Code tab at claude.ai/code and reconnect."};
  const headers = {Accept: "application/json"};
  let path = "/api/organizations";
  if (kind !== "orgs") {
    if (!/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(org))
      return {error: "Invalid workspace identifier."};
    Object.assign(headers, {
      "anthropic-version": "2023-06-01",
      "anthropic-beta": "ccr-byoc-2025-07-29",
      "anthropic-client-feature": "ccr",
      "x-organization-uuid": org
    });
    path = "/v1/code/sessions";
    const params = new URLSearchParams();
    if (kind === "list") {
      params.set("limit", "50");
      for (const status of archived ? ["archived"] : ["active", "paused"])
        params.append("statuses", status);
    } else {
      if (!/^(session|cse)_[a-zA-Z0-9_-]{1,128}$/.test(id))
        return {error: "Unexpected session identifier."};
      path += "/" + id;
      if (kind === "events") {
        path += "/events";
        params.set("limit", "100");
        params.set("sort_order", "asc");
      } else if (kind !== "detail") return {error: "Unexpected request."};
    }
    if (cursor) params.set("cursor", cursor);
    if (params.size) path += "?" + params;
  }
  try {
    const res = await fetch(path, {
      method: "GET", mode: "same-origin", credentials: "same-origin",
      redirect: "error", cache: "no-store", headers, signal: AbortSignal.timeout(45000)
    });
    if (!res.ok) return {error: "Claude returned HTTP " + res.status + " for " + kind + "."};
    if (!res.headers.get("content-type")?.includes("json"))
      return {error: "Claude did not return JSON. Check your sign-in and Code access."};
    const value = await res.json();
    if (kind === "orgs") {
      if (!Array.isArray(value)) return {error: "Unrecognized workspace list."};
      return {value: value.map(({uuid, name}) => ({uuid, name}))};
    }
    return {value};
  } catch {
    return {error: "Could not read " + kind + " from Claude. Check the tab, connection and sign-in."};
  }
}

export function reader(tabId) {
  return async (kind, org = "", id = "", cursor = "", archived = false) => {
    let result;
    try {
      const [frame] = await chrome.scripting.executeScript({
        target: {tabId}, func: readClaude, args: [kind, org, id, cursor, archived]
      });
      result = frame?.result;
    } catch {
      throw Error("Claude Code tab unavailable. Keep it open and click the extension there again.");
    }
    if (!result || result.error) throw Error(result?.error || "The browser returned no result.");
    return result.value;
  };
}

async function* pages(fetchPage) {
  const seen = new Set();
  let cursor = "";
  do {
    if (seen.has(cursor)) throw Error("Claude repeated a cursor. The result is incomplete.");
    seen.add(cursor);
    const page = await fetchPage(cursor);
    if (!Array.isArray(page?.data) || page.data.some(row => !row || typeof row !== "object" || Array.isArray(row)))
      throw Error("Unrecognized page format. No partial transcript will be saved.");
    cursor = page.next_cursor ?? "";
    if (typeof cursor !== "string" || (!cursor && (page.has_more || page.truncated)))
      throw Error("Missing or invalid continuation cursor.");
    yield page;
  } while (cursor);
}

const key = id => id.replace(/^cse_/, "session_");
const nonCode = new Set(["cowork-local", "cowork-remote", "config:cowork-remote",
  "config:chat-at-ccr", "config:hearth-closed-to-other-chats", "config:temporary-chat"]);

export async function listCloud(read, org) {
  const found = new Map();
  for (const archived of [false, true]) {
    for await (const page of pages(c => read("list", org, "", c, archived))) {
      for (const row of page.data) {
        if (!/^(session|cse)_[a-zA-Z0-9_-]{1,128}$/.test(row.id))
          throw Error("Unexpected session ID in the listing.");
        const kind = (row.environment_kind || "").toLowerCase().replace(/^environment_kind_/, "");
        if (kind === "bridge" || kind === "local" || row.tags?.some(tag => nonCode.has(tag))) continue;
        if (!found.has(key(row.id))) found.set(key(row.id), {
          id: row.id, title: row.title, archived, date: row.last_event_at || row.updated_at || row.created_at
        });
      }
    }
  }
  return [...found.values()];
}

export async function* transcript(read, org, row) {
  const detail = await read("detail", org, row.id);
  const metadata = detail?.session ?? detail?.response_shape ?? detail;
  if (typeof metadata?.id !== "string") throw Error("No session ID in Claude's detail response.");
  if (key(metadata.id) !== key(row.id))
    throw Error("The session details do not match the selected session.");
  for await (const page of pages(c => read("events", org, row.id, c))) {
    const events = [];
    for (const event of page.data) {
      if (event.session_id && key(event.session_id) !== key(row.id))
        throw Error("An event belongs to a different session.");
      if (["user", "assistant"].includes(event.payload?.type)) events.push(event);
    }
    yield {id: row.id, events, last: !page.next_cursor};
  }
}
