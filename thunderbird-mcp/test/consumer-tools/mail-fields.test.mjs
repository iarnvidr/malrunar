// Runs mail-fields.js against mock headers and folders: node --test test/consumer-tools/mail-fields.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Values built inside the vm context have another realm's prototypes; compare them by their JSON.
const plain = (value) => JSON.parse(JSON.stringify(value === undefined ? null : value));
const deepEqual = (actual, expected, message) => assert.deepStrictEqual(plain(actual), plain(expected), message);
const here = path.dirname(fileURLToPath(import.meta.url));
const consumer = process.env.CONSUMER_DIR || path.join(here, "..", "..", "consumer");
const template = fs.readFileSync(path.join(consumer, "mail-fields.js"), "utf8");
// The zone is a build-time setting; apply.py substitutes it the same way.
const source = template.replaceAll("@TIME_ZONE@", "Europe/Berlin");

function load(overrides = {}, text = source) {
  const calls = { paginate: [] };
  const context = {
    Intl, Date, Number, String, Set, Map, Object, Array, Math, console,
    MailServices: { accounts: { allIdentities: [{ email: "Me@Example.invalid" }] } },
    DEFAULT_MAX_RESULTS: 50, MAX_SEARCH_RESULTS_CAP: 200,
    getUserTags: () => [],
    getAccessibleAccounts: () => [],
    getAccessibleFolder: () => ({ error: "no folder" }),
    refreshImapFolderSync: () => {},
    dedupeSearchMessageResults: (rows) => rows,
    paginate: (rows, offset, limit) => {
      calls.paginate.push({ offset, limit });
      const start = offset > 0 ? Math.floor(offset) : 0;
      return {
        messages: rows.slice(start, start + limit).map((row) => { delete row._dateTs; return row; }),
        totalMatches: rows.length, offset: start, limit, hasMore: start + limit < rows.length,
      };
    },
    ...overrides,
  };
  vm.createContext(context);
  // The block declares consts and functions; expose them on one object.
  vm.runInContext(text + `
    this.api = { mfDateLocal, mfFolderType, mfNormalizeId, mfNormalizeSubject, mfConversationId, mfMessageFields, mfDecoratePage,
      mfAnnotateSearch, mfOffsetFor, getThread, mfListFolderMessages, mfConversationMembers };`, context);
  return { api: context.api, calls, context };
}

let keyCounter = 0;
function header({ id, refs = [], subject = "Subject", author = "Someone <someone@example.invalid>", date = Date.UTC(2026, 11, 15, 7, 23, 23) * 1000,
  flags = 0, keywords = "", threadId = 1 }) {
  return {
    messageId: id, numReferences: refs.length, getStringReference: (i) => refs[i], subject, mime2DecodedSubject: subject,
    author, mime2DecodedAuthor: author, recipients: "x@example.invalid", mime2DecodedRecipients: "x@example.invalid", ccList: "", date,
    flags, threadId, isRead: true, messageKey: ++keyCounter, isFlagged: false,
    getStringProperty: (name) => (name === "keywords" ? keywords : name === "preview" ? "preview text" : ""),
  };
}

function folder(name, flags, headers, extra = {}) {
  return {
    prettyName: name, URI: `imap://me@example.invalid/${name}`, flags, hasSubFolders: false, subFolders: [],
    msgDatabase: {
      enumerateMessages: () => headers,
      getMsgHdrForMessageID: (id) => headers.find((h) => h.messageId === id) || null,
      getMsgHdrForKey: (key) => headers.find((h) => h.messageKey === key) || null,
    },
    ...extra,
  };
}

test("dateLocal is the configured zone's time with the offset of that date, and date stays untouched", () => {
  const { api } = load();
  assert.equal(api.mfDateLocal(Date.UTC(2026, 11, 15, 7, 23, 23)), "2026-12-15T08:23:23+01:00");   // winter: +01:00, not +02:00
  assert.equal(api.mfDateLocal(Date.UTC(2026, 5, 15, 7, 23, 23)), "2026-06-15T09:23:23+02:00");    // summer
  assert.equal(api.mfDateLocal(Date.UTC(2026, 11, 15, 23, 59, 59)), "2026-12-16T00:59:59+01:00");  // crosses midnight
  assert.equal(api.mfDateLocal(Date.UTC(2026, 2, 29, 0, 59, 59)), "2026-03-29T01:59:59+01:00");    // just before the spring change
  assert.equal(api.mfDateLocal(Date.UTC(2026, 2, 29, 1, 0, 0)), "2026-03-29T03:00:00+02:00");      // just after
  assert.equal(api.mfDateLocal(Date.UTC(2026, 9, 25, 0, 59, 59)), "2026-10-25T02:59:59+02:00");    // before the autumn change
  assert.equal(api.mfDateLocal(Date.UTC(2026, 9, 25, 1, 0, 0)), "2026-10-25T02:00:00+01:00");      // after
  assert.equal(api.mfDateLocal(NaN), null);
  assert.equal(api.mfDateLocal(undefined), null);
  const fields = api.mfMessageFields(header({}), folder("INBOX", 0x1000), new Set());
  assert.equal(fields.dateLocal, "2026-12-15T08:23:23+01:00");
});

test("folder types follow Thunderbird's folder flags", () => {
  const { api } = load();
  for (const [flags, type] of [[0x1000, "inbox"], [0x200, "sent"], [0x400, "drafts"], [0x100, "trash"], [0x40000000, "junk"], [0x4000, "archive"],
    [0x400000, "templates"], [0x800, "queue"], [0, "folder"], [0x200 | 0x10000, "sent"]]) {
    assert.equal(api.mfFolderType({ flags }), type);
  }
  assert.equal(api.mfFolderType(undefined), "folder");
});

test("draft, sent, answered and forwarded come from folder type, identities, flags and keywords", () => {
  const { api } = load();
  const own = new Set(["me@example.invalid"]);
  const mine = "Me <ME@example.invalid>";
  const draft = api.mfMessageFields(header({ id: "d", author: mine }), folder("Drafts", 0x400), own);
  deepEqual([draft.isDraft, draft.isSent, draft.fromMe, draft.folderType], [true, false, true, "drafts"]);
  const sent = api.mfMessageFields(header({ id: "s", author: mine }), folder("Sent Items", 0x200), own);
  deepEqual([sent.isDraft, sent.isSent, sent.fromMe, sent.folderType], [false, true, true, "sent"]);
  const archived = api.mfMessageFields(header({ id: "a", author: mine }), folder("Archive", 0x4000), own);
  deepEqual([archived.isSent, archived.fromMe], [true, true]);                                   // written by me, kept elsewhere
  const trashed = api.mfMessageFields(header({ id: "t", author: mine }), folder("Deleted Items", 0x100), own);
  deepEqual([trashed.isSent, trashed.isDraft, trashed.fromMe], [false, false, true]);             // cannot be told apart from a draft
  const flaggedDraft = api.mfMessageFields(header({ id: "f", author: mine, keywords: "\\Draft" }), folder("Deleted Items", 0x100), own);
  deepEqual([flaggedDraft.isDraft, flaggedDraft.isSent], [true, false]);
  const outbox = api.mfMessageFields(header({ id: "q", author: mine }), folder("Outbox", 0x800), own);
  assert.equal(outbox.isSent, false);
  const received = api.mfMessageFields(header({ id: "r", flags: 0x2 }), folder("INBOX", 0x1000), own);
  deepEqual([received.answered, received.forwarded, received.isSent, received.fromMe], [true, false, false, false]);
  const forwarded = api.mfMessageFields(header({ id: "w", flags: 0x1000 }), folder("INBOX", 0x1000), own);
  deepEqual([forwarded.answered, forwarded.forwarded], [false, true]);
  const keyworded = api.mfMessageFields(header({ id: "k", keywords: "$Replied $Forwarded" }), folder("INBOX", 0x1000), own);
  deepEqual([keyworded.answered, keyworded.forwarded], [true, true]);
});

test("a header that cannot be read costs a field, not the call", () => {
  const { api } = load();
  const broken = { ...header({ id: "x" }), getStringProperty: () => { throw new Error("boom"); }, getStringReference: () => { throw new Error("boom"); } };
  const fields = api.mfMessageFields(broken, folder("INBOX", 0x1000), new Set());
  assert.equal(fields.folderType, "inbox");
  assert.equal(fields.dateLocal, "2026-12-15T08:23:23+01:00");
  assert.equal(fields.conversationId, "x");
});

test("conversation ids are the root reference, the message itself, or the normalised subject", () => {
  const { api } = load();
  assert.equal(api.mfConversationId(header({ id: "a@x" })), "a@x");
  assert.equal(api.mfConversationId(header({ id: "b@x", refs: ["<a@x>", "<b0@x>"] })), "a@x");
  assert.equal(api.mfConversationId(header({ id: "", subject: "RE: Sv: Fwd: Weekly  Report" })), "subject:weekly report");
  assert.equal(api.mfNormalizeSubject("AW: Re[2]: Hello"), "hello");
  assert.equal(api.mfNormalizeSubject("Return of the king"), "return of the king");
  assert.equal(api.mfNormalizeId(" <a@b> "), "a@b");
});

test("getThread finds a conversation across folders, sent copies included, oldest first", () => {
  const original = header({ id: "o@x", subject: "Plan", date: Date.UTC(2026, 11, 15, 8, 0, 0) * 1000, author: "Sam <s@example.invalid>" });
  const reply = header({ id: "r@x", refs: ["<o@x>"], subject: "Re: Plan", date: Date.UTC(2026, 11, 15, 10, 11, 0) * 1000, author: "Me <me@example.invalid>", flags: 0x10 });
  const draftCopy = header({ id: "r@x", refs: ["<o@x>"], subject: "Re: Plan", date: Date.UTC(2026, 11, 15, 10, 9, 0) * 1000, author: "Me <me@example.invalid>", flags: 0x10 });
  const lateReply = header({ id: "l@x", refs: ["<o@x>", "<r@x>"], subject: "Re: Plan", date: Date.UTC(2026, 11, 16, 8, 0, 0) * 1000, author: "Sam <s@example.invalid>" });
  const truncatedRefs = header({ id: "t@x", refs: ["<r@x>"], subject: "Re: Plan", date: Date.UTC(2026, 11, 17, 8, 0, 0) * 1000 });   // starts later in the chain
  const noHeaders = header({ id: "n@x", subject: "RE: Plan", flags: 0x10, date: Date.UTC(2026, 11, 18, 8, 0, 0) * 1000 });           // a reply that lost its headers
  const unrelated = header({ id: "u@x", subject: "Lunch", date: Date.UTC(2026, 11, 15, 9, 0, 0) * 1000 });
  const recurring = header({ id: "w@x", subject: "Plan", date: Date.UTC(2026, 11, 19, 9, 0, 0) * 1000 });                              // same subject, no Re: another mail
  const inbox = folder("INBOX", 0x1000, [original, lateReply, truncatedRefs, unrelated, noHeaders, recurring]);
  const sent = folder("Sent Items", 0x200, [reply]);
  const deleted = folder("Deleted Items", 0x100, [draftCopy]);
  const { api } = load({
    getAccessibleAccounts: () => [{ incomingServer: { rootFolder: { ...folder("root", 0x20 * 0, []), hasSubFolders: true, subFolders: [inbox, sent, deleted] } } }],
    getAccessibleFolder: (uri) => {
      const found = [inbox, sent, deleted].find((f) => f.URI === uri);
      return found ? { folder: found } : { error: "no" };
    },
  });
  const byConversation = api.getThread({ conversationId: "o@x" });
  deepEqual(byConversation.messages.map((m) => [m.id, m.folderType, m.isSent, m.isDraft]), [
    ["o@x", "inbox", false, false], ["r@x", "trash", false, false], ["r@x", "sent", true, false],
    ["l@x", "inbox", false, false], ["t@x", "inbox", false, false], ["n@x", "inbox", false, false]]);
  assert.equal(byConversation.conversationId, "o@x");
  assert.equal(byConversation.totalMatches, 6);
  assert.equal(byConversation.hasMore, false);
  assert.equal(byConversation.timeZone, "Europe/Berlin");
  assert.equal(byConversation.messages[1].dateLocal, "2026-12-15T11:09:00+01:00");   // the draft copy in Deleted Items: 11:09
  assert.equal(byConversation.messages[2].dateLocal, "2026-12-15T11:11:00+01:00");   // the sent copy: 11:11
  const byMessage = api.getThread({ messageId: "l@x", folderPath: inbox.URI });
  deepEqual(byMessage.messages.map((m) => m.id), byConversation.messages.map((m) => m.id));
  assert.equal(byMessage.messages.some((m) => m.id === "u@x" || m.id === "w@x"), false);
  const newestFirst = api.getThread({ conversationId: "o@x", sortOrder: "desc", maxResults: 2 });
  deepEqual([newestFirst.messages.map((m) => m.id), newestFirst.hasMore], [["n@x", "t@x"], true]);
  assert.match(api.getThread({}).error, /conversationId/);
  assert.match(api.getThread({ messageId: "zz", folderPath: inbox.URI }).error, /not found/);
  assert.match(api.getThread({ messageId: "o@x", folderPath: "imap://nowhere" }).error, /no/);
  deepEqual(api.getThread({ conversationId: "nothing@x" }).messages, []);
});

test("page decoration adds the fields to the rows of search results without touching the old ones", () => {
  const original = header({ id: "o@x", author: "Me <me@example.invalid>" });
  const sent = folder("Sent Items", 0x200, [original]);
  const { api } = load({ getAccessibleFolder: () => ({ folder: sent }) });
  const page = [{ id: "o@x", folderPath: sent.URI, subject: "S", date: "2026-12-15T07:23:23.000Z", read: true, tags: [] }, { id: "gone@x", folderPath: sent.URI }, null];
  api.mfDecoratePage(page);
  assert.equal(page[0].date, "2026-12-15T07:23:23.000Z");
  assert.equal(page[0].dateLocal, "2026-12-15T08:23:23+01:00");
  deepEqual([page[0].isSent, page[0].folderType, page[0].conversationId], [true, "sent", "o@x"]);
  assert.equal(page[1].dateLocal, undefined);
  assert.equal(page[1].id, "gone@x");
  api.mfDecoratePage(page);                                                    // already decorated rows are left alone
});

test("envelope is opt-in, and a text query says what it could not see", () => {
  const { api } = load();
  assert.equal(api.mfOffsetFor({ envelope: true }), 0);
  assert.equal(api.mfOffsetFor({ envelope: true, offset: 5 }), 5);
  assert.equal(api.mfOffsetFor({}), undefined);
  assert.equal(api.mfOffsetFor({ envelope: false }), undefined);
  const array = [{ id: "a" }];
  assert.equal(api.mfAnnotateSearch(array, { query: "x" }), array);          // still a plain array; each row says it matched the preview only
  assert.equal(array[0].previewOnly, true);
  const bodyArray = [{ id: "b" }];
  api.mfAnnotateSearch(bodyArray, { query: "x", searchBody: true });
  const listArray = [{ id: "c" }];
  api.mfAnnotateSearch(listArray, { query: "" });
  assert.deepEqual([bodyArray[0].previewOnly, listArray[0].previewOnly], [undefined, undefined]);
  const withQuery = api.mfAnnotateSearch({ messages: [], totalMatches: 0 }, { query: "salt" });
  deepEqual([withQuery.bodySearched, withQuery.previewOnly, withQuery.timeZone], [false, true, "Europe/Berlin"]);
  assert.match(withQuery.searchScope, /searchBody/);
  const body = api.mfAnnotateSearch({ messages: [] }, { query: "salt", searchBody: true });
  deepEqual([body.bodySearched, body.previewOnly], [true, undefined]);
  const listing = api.mfAnnotateSearch({ messages: [] }, { query: "" });
  assert.equal(listing.bodySearched, undefined);
  deepEqual(api.mfAnnotateSearch({ error: "x" }, { query: "x" }), { error: "x" });
  assert.equal(api.mfAnnotateSearch(undefined, {}), undefined);
});

test("listFolderMessages is a query-less search with the envelope", async () => {
  const seen = [];
  const sent = folder("Sent Items", 0x200, []);
  const { api } = load({
    getAccessibleFolder: (uri) => (uri === sent.URI ? { folder: sent } : { error: "no folder" }),
    searchMessages: async (...args) => { seen.push(args); return { messages: [{ id: "a" }], totalMatches: 1, offset: 0, limit: 50, hasMore: false }; },
  });
  const out = await api.mfListFolderMessages({ folderPath: sent.URI, maxResults: 20 });
  deepEqual([out.folderType, out.folderPath, out.timeZone], ["sent", sent.URI, "Europe/Berlin"]);
  deepEqual(seen[0].slice(0, 6), ["", sent.URI, undefined, undefined, 20, 0]);
  assert.equal(seen[0][10], false);                                           // subfolders only when asked for
  assert.equal(seen[0][13], false);                                           // every location, no dedup
  assert.match((await api.mfListFolderMessages({})).error, /folderPath/);
  assert.match((await api.mfListFolderMessages({ folderPath: "imap://x" })).error, /no folder/);
});

test("getThread reaches the Sent copy when the mailbox is larger than the scan, and only refreshes the folders that matter", () => {
  const original = header({ id: "root@x", subject: "Big", date: Date.UTC(2026, 11, 1, 8, 0, 0) * 1000 });
  const sentReply = header({ id: "mine@x", refs: ["<root@x>"], subject: "Re: Big", date: Date.UTC(2026, 11, 2, 8, 0, 0) * 1000, author: "Me <me@example.invalid>", flags: 0x10 });
  const filler = Array.from({ length: 700 }, (_, i) => header({ id: `bulk${i}@x`, subject: `Bulk ${i}` }));
  const inbox = folder("INBOX", 0x1000, [...filler, original]);
  const sent = folder("Sent Items", 0x200, [sentReply]);
  const archive = folder("Archive", 0x4000, filler.map((h, i) => header({ id: `old${i}@x`, subject: `Old ${i}` })));
  const refreshed = [];
  const { api } = load({
    getAccessibleAccounts: () => [{ incomingServer: { rootFolder: { prettyName: "root", flags: 0x20 * 0, hasSubFolders: true, subFolders: [archive, inbox, sent] } } }],
    refreshImapFolderSync: (f) => refreshed.push(f.prettyName),
  });
  // The scan cap is a constant of the block; run the same block with a small one.
  const small = load({
    getAccessibleAccounts: () => [{ incomingServer: { rootFolder: { prettyName: "root", flags: 0, hasSubFolders: true, subFolders: [archive, inbox, sent] } } }],
    refreshImapFolderSync: (f) => refreshed.push(f.prettyName),
  }, source.replace("const MF_THREAD_SCAN_CAP = 150000;", "const MF_THREAD_SCAN_CAP = 300;"));
  const out = small.api.getThread({ conversationId: "root@x" });
  deepEqual(out.messages.map((m) => [m.id, m.folderType]), [["mine@x", "sent"]]);   // Sent was scanned first, before the cap ran out
  assert.equal(out.scanTruncated, true);
  deepEqual(refreshed, ["Sent Items", "INBOX"]);                                              // the Archive is neither scanned nor refreshed
  const full = api.getThread({ conversationId: "root@x" });
  deepEqual(full.messages.map((m) => m.id), ["root@x", "mine@x"]);
  assert.equal(full.scanTruncated, undefined);
});

test("the time zone is a parameter", () => {
  const { api } = load({}, template.replaceAll("@TIME_ZONE@", "UTC"));
  assert.equal(api.mfDateLocal(Date.UTC(2026, 0, 15, 7, 0, 0)), "2026-01-15T07:00:00+00:00");
  const west = load({}, template.replaceAll("@TIME_ZONE@", "America/New_York")).api;
  assert.equal(west.mfDateLocal(Date.UTC(2026, 0, 15, 7, 0, 0)), "2026-01-15T02:00:00-05:00");
});
