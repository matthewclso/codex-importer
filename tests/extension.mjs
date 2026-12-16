import assert from "node:assert/strict";
import test from "node:test";
import {listCloud, transcript} from "../src/codex_importer/extension/claude.js";

const row = {id: "cse_First", title: "Example", updated_at: "2026-01-02T00:00:00Z"};

test("listing follows cursors, filters other products and sends only metadata", async () => {
  const sessions = await listCloud((kind, org, id, cursor, archived) => {
    assert.equal(kind, "list");
    if (archived) return {data: [{...row, id: "session_Old"}]};
    if (!cursor) return {data: [{...row, extra: "private"}], next_cursor: "next"};
    assert.equal(cursor, "next");
    return {data: [{id: "session_First"}, {id: "session_Local", environment_kind: "ENVIRONMENT_KIND_BRIDGE"},
      {id: "session_Cowork", tags: ["cowork-remote"]}]};
  }, "org");
  assert.deepEqual(sessions, [
    {id: row.id, title: row.title, date: row.updated_at, archived: false},
    {id: "session_Old", title: row.title, date: row.updated_at, archived: true}
  ]);
});

async function collect(read) {
  const result = [];
  for await (const page of transcript(read, "org", row)) result.push(page);
  return result;
}

test("selected session streams in order and accepts both ID forms", async () => {
  const prompt = {session_id: "session_First", payload: {type: "user"}};
  const answer = {session_id: row.id, payload: {type: "assistant"}};
  const pages = await collect((kind, org, id, cursor) => {
    assert.equal(id, row.id);
    if (kind === "detail") return {response_shape: {id: "session_First"}};
    assert.equal(kind, "events");
    if (!cursor) return {data: [{payload: {type: "system"}}, prompt], next_cursor: "more"};
    assert.equal(cursor, "more");
    return {data: [answer]};
  });
  assert.deepEqual(pages, [
    {id: row.id, events: [prompt], last: false},
    {id: row.id, events: [answer], last: true}
  ]);
});

test("incomplete and unrelated responses stop the download", async () => {
  await assert.rejects(collect(() => ({session: {id: "session_Other"}})), /do not match/);
  for (const [page, error] of [
    [{data: {}, next_cursor: "x"}, /page format/],
    [{data: [], has_more: true}, /continuation cursor/],
    [{data: [], next_cursor: "x"}, /repeated a cursor/],
    [{data: [{session_id: "session_Other"}]}, /different session/]
  ]) {
    await assert.rejects(collect(kind => kind === "detail" ? {session: row} : page), error);
  }
});
