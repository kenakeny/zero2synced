// Runs the real client against canned responses: `npm test`.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

const store = new Map();
globalThis.localStorage = {
  getItem: (k) => store.get(k) ?? null,
  setItem: (k, v) => store.set(k, v),
  removeItem: (k) => store.delete(k),
};
const { auth, sendMessage, setUnauthorizedHandler, token } = await import("./api.js");

let loggedOut;
beforeEach(() => {
  loggedOut = false;
  setUnauthorizedHandler(() => (loggedOut = true));
  token.set("jwt");
});

const respond = (status, body) => {
  globalThis.fetch = async () =>
    new Response(typeof body === "string" ? body : JSON.stringify(body), { status });
};

async function events(body) {
  respond(200, body);
  const seen = [];
  await sendMessage("s1", "hi", { onEvent: (e) => seen.push(e) });
  return seen;
}

test("a wrong password is not an expired session", async () => {
  respond(401, { detail: "Incorrect email or password." });
  await assert.rejects(auth.login("a@b.co", "nope"), { message: "Incorrect email or password." });
  assert.equal(loggedOut, false);
});

test("an invalid token logs out", async () => {
  respond(401, { detail: "Invalid or expired token" });
  await assert.rejects(auth.me(), { status: 401, message: /session expired/ });
  assert.equal(loggedOut, true);
  assert.equal(token.get(), null);
});

test("a server failure keeps the token", async () => {
  respond(503, "upstream down");
  await assert.rejects(auth.me(), { status: 503 });
  assert.equal(loggedOut, false);
  assert.equal(token.get(), "jwt");
});

test("validation errors and rate limits are readable", async () => {
  respond(422, { detail: [{ loc: ["body", "email"], msg: "value is not a valid email address" }] });
  await assert.rejects(auth.signup("x", "y"), { message: "value is not a valid email address" });
  respond(429, { error: "Rate limit exceeded: 5 per 1 minute" });
  await assert.rejects(auth.signup("x", "y"), { message: /Too many requests/ });
});

for (const [name, eol] of [["LF", "\n"], ["CRLF", "\r\n"]]) {
  test(`a stream with ${name} line endings and no final blank line completes`, async () => {
    const body = [": ping", "", "event: token", 'data: {"text":"Hi"}', "", "event: done", 'data: {"text":"Hi"}'];
    assert.deepEqual(await events(body.join(eol)), [
      { event: "token", data: { text: "Hi" } },
      { event: "done", data: { text: "Hi" } },
    ]);
  });
}

test("a final frame cut off part-way is not delivered", async () => {
  assert.deepEqual(await events('event: done\ndata: {"text":"H'), []);
});
