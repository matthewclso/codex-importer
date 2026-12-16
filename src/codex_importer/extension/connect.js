import {reader, listCloud, transcript} from "./claude.js";

const $ = id => document.getElementById(id);
const tabId = Number(location.hash.slice(1));
const read = reader(tabId);
const status = text => { $("status").textContent = text; };
function screen(title, hint, message) {
  $("heading").textContent = title;
  $("hint").textContent = hint;
  status(message);
}
function fail(message) {
  $("pair").hidden = $("workspace").hidden = true;
  $("status").classList.add("error");
  screen("Connection stopped", "In Codex Importer, reconnect with a new code.", message);
}
if (!tabId) fail("Click the extension while viewing https://claude.ai/code.");

async function workspace() {
  const options = await read("orgs");
  if (!options.length) throw Error("No Claude workspace found. Check that you are signed in.");
  if (options.length === 1) return options[0].uuid;
  screen("Choose your workspace", "Only sessions in the selected workspace will be listed.", "");
  for (const [i, org] of options.entries()) $("org").add(new Option(org.name || "Workspace " + (i+1), org.uuid));
  $("workspace").hidden = false;
  return new Promise(resolve => {
    $("workspace").onsubmit = event => {
      event.preventDefault();
      $("workspace").hidden = true;
      resolve($("org").value);
    };
  });
}

$("pair").onsubmit = async event => {
  event.preventDefault();
  const match = /^(\d{4,5})-([a-f0-9]{32})$/.exec($("code").value.trim());
  if (!match || Number(match[1]) > 65535) { status("Paste the whole pairing code from Codex Importer."); return; }
  $("pair").hidden = true;
  $("code").value = "";
  const url = "http://127.0.0.1:" + match[1];
  async function send(action, data = {}) {
    try {
      const response = await fetch(url + "/" + action, {
        method: "POST", redirect: "error", credentials: "omit",
        headers: {"Content-Type": "application/json", "X-Pair-Code": match[2]},
        body: JSON.stringify(data)
      });
      if (response.ok) return await response.json();
    } catch {}
    throw Error("Terminal unavailable or pairing refused. Check the code and that Codex Importer is running.");
  }
  let paired = false;
  try {
    status("Connecting to Codex Importer…");
    const reply = await send("pair", {version: 1});
    if (reply.version !== 1) throw Error("Update Codex Importer and reload the extension.");
    paired = true;
    const org = await workspace();
    const hint = "Keep this tab and Claude Code open. Cloud originals are always kept.";
    screen("Loading sessions", hint, "Reading the session list…");
    const sessions = await listCloud(read, org);
    const listing = await send("list", {sessions});
    if (listing.done) {
      screen("List sent", "See your terminal. You can close this tab.", "No transcripts were requested.");
      return;
    }
    while (true) {
      screen("Return to Codex Importer", hint,
        sessions.length + " cloud sessions connected. Select sessions, choose a project and confirm Import in the terminal.");
      const job = await send("next");
      if (job.wait) continue;
      if (!job.id) break;
      const row = sessions.find(s => s.id === job.id);
      if (!row) throw Error("Session missing from this workspace. Please reconnect.");
      try {
        let count = 0;
        screen("Reading cloud session", hint, "Checking the selected session…");
        for await (const page of transcript(read, org, row)) {
          status("Sending page " + (++count) + " to Codex Importer…");
          await send("page", page);
        }
      } catch (err) {
        await send("page", {id: job.id, error: err.message});
      }
    }
    screen("Disconnected", "You can close this tab.", "Start a new connection from Codex Importer if needed.");
  } catch (err) {
    if (paired) await send("error", {error: err.message}).catch(() => {});
    fail(err.message);
  }
};
