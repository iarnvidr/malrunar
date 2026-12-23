// Extra fields and two tools for the Thunderbird MCP add-on's message tools. apply.py inserts this block into
// mcp_server/api.js, in the scope that holds searchMessages and paginate, so it uses that scope's helpers
// (getAccessibleAccounts, isFolderAccessible, getAccessibleFolder, refreshImapFolderSync, getUserTags, paginate,
// dedupeSearchMessageResults and the *_CAP constants). It only ADDS fields and tools. Every added field is computed
// inside a try/catch, so a header that cannot be read costs a field, never the call. @TIME_ZONE@ is replaced by
// MALRUNAR_THUNDERBIRD_MCP_TIME_ZONE.
// BEGIN MALRUNAR MAIL FIELDS
const MF_TIME_ZONE = "@TIME_ZONE@";
const MF_FLAG_REPLIED = 0x00000002;
const MF_FLAG_HAS_RE = 0x00000010;
const MF_FLAG_FORWARDED = 0x00001000;
const MF_FOLDER_FLAGS = [
  [0x00001000, "inbox"], [0x00000200, "sent"], [0x00000400, "drafts"], [0x00000100, "trash"],
  [0x00400000, "templates"], [0x00000800, "queue"], [0x40000000, "junk"], [0x00004000, "archive"],
];
const MF_THREAD_SCAN_CAP = 150000;   // header records looked at per getThread call (compact strings, no header objects)
const MF_THREAD_CAP = 2000;          // messages of one conversation that are returned
let mfIdentityCache = { at: 0, addresses: new Set() };

/** Local time with offset, e.g. 2026-01-15T08:00:00+01:00, for a time in milliseconds since the epoch. */
function mfDateLocal(ms, timeZone) {
  if (typeof ms !== "number" || !Number.isFinite(ms)) return null;
  const parts = {};
  for (const part of new Intl.DateTimeFormat("en-GB", {
    timeZone: timeZone || MF_TIME_ZONE, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  }).formatToParts(new Date(ms))) parts[part.type] = part.value;
  const wholeSecond = Math.floor(ms / 1000) * 1000;
  const asUtc = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second);
  const offset = Math.round((asUtc - wholeSecond) / 60000);
  const sign = offset < 0 ? "-" : "+";
  const hh = String(Math.floor(Math.abs(offset) / 60)).padStart(2, "0");
  const mm = String(Math.abs(offset) % 60).padStart(2, "0");
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}:${parts.second}${sign}${hh}:${mm}`;
}

function mfFolderType(folder) {
  const flags = Number(folder?.flags) || 0;
  for (const [bit, name] of MF_FOLDER_FLAGS) if (flags & bit) return name;
  return "folder";
}

/** A Message-ID without angle brackets and whitespace (case is kept: the local part is case-sensitive). */
function mfNormalizeId(value) {
  let id = String(value ?? "").trim();
  if (id.startsWith("<") && id.endsWith(">")) id = id.slice(1, -1).trim();
  return id;
}

/** Subject without reply/forward prefixes (Re, Fw, Fwd, Sv, Vs, Aw, Wg, Antw, Tr) and case/space differences. */
function mfNormalizeSubject(subject) {
  let text = String(subject ?? "").trim();
  for (let i = 0; i < 10; i++) {
    const next = text.replace(/^(?:re|fwd?|sv|vs|aw|wg|antw|tr|r|enc)(?:\[\d+\])?\s*:\s*/i, "");
    if (next === text) break;
    text = next;
  }
  return text.replace(/\s+/g, " ").trim().toLowerCase();
}

function mfReferences(msgHdr) {
  const ids = [];
  try {
    const count = Number(msgHdr.numReferences) || 0;
    for (let i = 0; i < count; i++) {
      const id = mfNormalizeId(msgHdr.getStringReference(i));
      if (id) ids.push(id);
    }
  } catch {
    // A header whose references cannot be read simply has none.
  }
  return ids;
}

/** The id a conversation is known by: the first reference (the thread's root) or the message itself. "subject:" is the fallback. */
function mfConversationId(msgHdr) {
  const refs = mfReferences(msgHdr);
  const root = refs[0] || mfNormalizeId(msgHdr.messageId);
  if (root) return root;
  const subject = mfNormalizeSubject(msgHdr.mime2DecodedSubject || msgHdr.subject);
  return subject ? `subject:${subject}` : null;
}

function mfKeywords(msgHdr) {
  try {
    return new Set((msgHdr.getStringProperty("keywords") || "").toLowerCase().split(/\s+/).filter(Boolean));
  } catch {
    return new Set();
  }
}

function mfAddressOf(author) {
  const text = String(author ?? "");
  const angle = text.match(/<([^<>\s]+)>/);
  return (angle ? angle[1] : text.trim()).toLowerCase();
}

/** The addresses of the account's own identities (cached for a minute). */
function mfOwnAddresses(now) {
  const at = typeof now === "number" ? now : Date.now();
  if (at - mfIdentityCache.at < 60000 && mfIdentityCache.addresses.size) return mfIdentityCache.addresses;
  const addresses = new Set();
  try {
    for (const identity of MailServices.accounts.allIdentities) {
      if (identity?.email) addresses.add(String(identity.email).toLowerCase());
    }
  } catch {
    // No identities known: fromMe stays false.
  }
  mfIdentityCache = { at, addresses };
  return addresses;
}

/**
 * The added fields of a message: dateLocal (in the configured time zone; `date` stays UTC), folderType, isDraft, isSent, fromMe,
 * answered, forwarded and conversationId. isDraft is "in a Drafts folder or flagged as a draft". isSent is "in a Sent folder",
 * or "written by one of the account's own identities (fromMe) and not a draft, in a folder that is not Drafts, Deleted Items, Junk,
 * Templates or the Outbox": a message of yours in Deleted Items can be a deleted sent mail or an unsent draft that was thrown
 * away, which a header cannot tell apart, so there isSent is false (look for a copy in Sent with getThread).
 */
function mfMessageFields(msgHdr, folder, own) {
  const out = {};
  const attempt = (fn) => { try { fn(); } catch { /* the field is left out */ } };
  const flags = Number(msgHdr.flags) || 0;
  const type = mfFolderType(folder);
  attempt(() => {
    if (msgHdr.date) out.dateLocal = mfDateLocal(msgHdr.date / 1000);
  });
  out.folderType = type;
  attempt(() => {
    const keywords = mfKeywords(msgHdr);
    const fromMe = (own || mfOwnAddresses()).has(mfAddressOf(msgHdr.author));
    out.isDraft = type === "drafts" || keywords.has("\\draft") || keywords.has("draft") || keywords.has("$draft");
    out.fromMe = fromMe;
    out.isSent = type === "sent" || (fromMe && !out.isDraft && !["drafts", "trash", "junk", "templates", "queue"].includes(type));
    out.answered = !!(flags & MF_FLAG_REPLIED) || keywords.has("$replied") || keywords.has("\\answered") || keywords.has("answered");
    out.forwarded = !!(flags & MF_FLAG_FORWARDED) || keywords.has("$forwarded") || keywords.has("forwarded");
  });
  attempt(() => {
    const id = mfConversationId(msgHdr);
    if (id) out.conversationId = id;
  });
  return out;
}

/** Adds the fields to the rows of one page of results. The header is looked up again by Message-ID in the row's folder. */
function mfDecoratePage(page) {
  const own = mfOwnAddresses();
  const folders = new Map();
  for (const row of page) {
    try {
      if (!row || row.conversationId !== undefined || !row.folderPath) continue;
      let entry = folders.get(row.folderPath);
      if (!entry) {
        const found = getAccessibleFolder(row.folderPath);
        entry = { folder: found.folder || null, db: found.folder ? found.folder.msgDatabase : null };
        folders.set(row.folderPath, entry);
      }
      if (!entry.db || typeof entry.db.getMsgHdrForMessageID !== "function") continue;
      const msgHdr = entry.db.getMsgHdrForMessageID(row.id);
      if (msgHdr) Object.assign(row, mfMessageFields(msgHdr, entry.folder, own));
    } catch {
      // The row keeps the fields it has.
    }
  }
  return page;
}

/** Search/recent results with opt-in `envelope`, and what a text query could and could not see. */
function mfAnnotateSearch(out, args) {
  const textQuery = typeof args.query === "string" && args.query.trim() && args.searchBody !== true;
  if (textQuery && Array.isArray(out)) {
    // The plain array has no place for a note, so each row says that the match was made on the preview only.
    for (const row of out) if (row && typeof row === "object") row.previewOnly = true;
    return out;
  }
  if (out && typeof out === "object" && Array.isArray(out.messages)) {
    if (typeof args.query === "string" && args.query.trim()) {
      out.bodySearched = args.searchBody === true;
      if (args.searchBody !== true) {
        out.previewOnly = true;
        out.searchScope = "subject, author, recipients, cc and the first ~200 characters of the body (preview); pass searchBody:true to search whole bodies";
      }
    }
    out.timeZone = MF_TIME_ZONE;
  }
  return out;
}

/** The offset to hand to paginate: with `envelope: true`, an omitted offset becomes 0 so that the {messages, ...} shape is returned. */
function mfOffsetFor(args) {
  return args.envelope === true && (args.offset === undefined || args.offset === null) ? 0 : args.offset;
}

function mfRowFor(msgHdr, folder) {
  const row = {
    id: msgHdr.messageId,
    threadId: msgHdr.threadId, // folder-local
    subject: msgHdr.mime2DecodedSubject || msgHdr.subject,
    author: msgHdr.mime2DecodedAuthor || msgHdr.author,
    recipients: msgHdr.mime2DecodedRecipients || msgHdr.recipients,
    ccList: msgHdr.ccList,
    date: msgHdr.date ? new Date(msgHdr.date / 1000).toISOString() : null,
    folder: folder.prettyName,
    folderPath: folder.URI,
    read: msgHdr.isRead,
    flagged: msgHdr.isFlagged,
    tags: getUserTags(msgHdr),
    _dateTs: msgHdr.date || 0,
  };
  const preview = msgHdr.getStringProperty("preview") || "";
  if (preview) row.preview = preview;
  return row;
}

/** Union-find over message ids: ids that appear together in a message's Message-ID/References belong to one conversation. */
function mfConversationMembers(records, seedKeys, subjectKeys) {
  const parent = new Map();
  const find = (id) => {
    let root = id;
    while (parent.get(root) !== root) root = parent.get(root);
    while (parent.get(id) !== root) { const next = parent.get(id); parent.set(id, root); id = next; }
    return root;
  };
  const union = (a, b) => {
    if (!parent.has(a)) parent.set(a, a);
    if (!parent.has(b)) parent.set(b, b);
    const ra = find(a), rb = find(b);
    if (ra !== rb) parent.set(ra, rb);
  };
  for (const record of records) {
    const ids = [record.id, ...record.refs].filter(Boolean);
    for (const id of ids) if (!parent.has(id)) parent.set(id, id);
    for (let i = 1; i < ids.length; i++) union(ids[0], ids[i]);
  }
  const wanted = new Set();
  for (const record of records) {
    if (seedKeys.has(record.key)) wanted.add(find(record.id || record.refs[0]));
  }
  const members = records.filter((record) => {
    const anchor = record.id || record.refs[0];
    return anchor && wanted.has(find(anchor));
  });
  // Replies that lost their References/In-Reply-To headers: marked as a reply, no references at all, and the same normalised
  // subject as a message that is already in the conversation.
  const subjects = new Set([...subjectKeys, ...members.map((record) => record.subject)].filter(Boolean));
  const inside = new Set(members);
  for (const record of records) {
    if (!inside.has(record) && record.hasRe && !record.refs.length && subjects.has(record.subject)) members.push(record);
  }
  return members;
}

/**
 * All messages of one conversation across every accessible folder (Sent, Drafts and Deleted Items included), oldest first.
 * Identify the conversation by `conversationId` (from any search result) or by messageId + folderPath.
 */
function getThread(args) {
  const seeds = new Set();
  const subjectKeys = new Set();
  if (typeof args.conversationId === "string" && args.conversationId) {
    seeds.add(args.conversationId);
    if (args.conversationId.startsWith("subject:")) subjectKeys.add(args.conversationId.slice(8));
  } else if (args.messageId && args.folderPath) {
    const found = getAccessibleFolder(args.folderPath);
    if (found.error) return found;
    const db = found.folder.msgDatabase;
    const msgHdr = db && typeof db.getMsgHdrForMessageID === "function" ? db.getMsgHdrForMessageID(args.messageId) : null;
    if (!msgHdr) return { error: `Message not found: ${args.messageId}` };
    const key = mfConversationId(msgHdr);
    if (key) seeds.add(key);
    const subject = mfNormalizeSubject(msgHdr.mime2DecodedSubject || msgHdr.subject);
    if (subject) subjectKeys.add(subject);
  } else {
    return { error: "Give conversationId, or messageId and folderPath" };
  }

  // Scan compact records only (strings, no header objects), sent/drafts/deleted/inbox first so that a mailbox larger than the scan cap
  // still has the copies that matter. Only those four folders are refreshed over IMAP; the others are read as they are cached.
  const folders = [];
  const collect = (folder) => {
    try {
      if (!(folder.flags & 0x00000020)) folders.push(folder);   // virtual (search) folders only repeat other folders
    } catch {
      // Skip inaccessible folders
    }
    try {
      if (folder.hasSubFolders) for (const sub of folder.subFolders) collect(sub);
    } catch {
      // Skip inaccessible folders
    }
  };
  if (args.folderPath && !args.messageId) {
    const found = getAccessibleFolder(args.folderPath);
    if (found.error) return found;
    collect(found.folder);
  } else {
    for (const account of getAccessibleAccounts()) collect(account.incomingServer.rootFolder);
  }
  const rank = { sent: 0, drafts: 1, trash: 2, inbox: 3 };
  const ranked = folders.map((folder, index) => ({ folder, index, rank: rank[mfFolderType(folder)] ?? 4 }));
  ranked.sort((x, y) => x.rank - y.rank || x.index - y.index);

  const records = [];
  let scanTruncated = false;
  for (const { folder, rank: folderRank } of ranked) {
    if (records.length >= MF_THREAD_SCAN_CAP) { scanTruncated = true; break; }
    try {
      if (folderRank < 4) refreshImapFolderSync(folder);
      const db = folder.msgDatabase;
      if (!db) continue;
      for (const msgHdr of db.enumerateMessages()) {
        if (records.length >= MF_THREAD_SCAN_CAP) { scanTruncated = true; break; }
        records.push({
          folder, hdrKey: msgHdr.messageKey, refs: mfReferences(msgHdr), id: mfNormalizeId(msgHdr.messageId), key: mfConversationId(msgHdr),
          hasRe: !!((Number(msgHdr.flags) || 0) & MF_FLAG_HAS_RE),
          subject: mfNormalizeSubject(msgHdr.mime2DecodedSubject || msgHdr.subject),
        });
      }
    } catch {
      // Skip inaccessible folders
    }
  }

  let members = mfConversationMembers(records, seeds, subjectKeys);
  let threadTruncated = false;
  if (members.length > MF_THREAD_CAP) { members = members.slice(0, MF_THREAD_CAP); threadTruncated = true; }
  members = members.map((record) => {
    let msgHdr = null;
    try {
      msgHdr = record.folder.msgDatabase.getMsgHdrForKey(record.hdrKey);
    } catch {
      // The message went away since the scan.
    }
    return msgHdr ? { ...record, msgHdr } : null;
  }).filter(Boolean);
  const own = mfOwnAddresses();
  let rows = members.map((record) => {
    const row = mfRowFor(record.msgHdr, record.folder);
    return Object.assign(row, mfMessageFields(record.msgHdr, record.folder, own));
  });
  if (args.dedupByMessageId === true) rows = dedupeSearchMessageResults(rows);
  rows.sort((a, b) => (args.sortOrder === "desc" ? b._dateTs - a._dateTs : a._dateTs - b._dateTs));
  const requested = Number(args.maxResults);
  const limit = Math.min(Number.isFinite(requested) && requested > 0 ? Math.floor(requested) : DEFAULT_MAX_RESULTS, MAX_SEARCH_RESULTS_CAP);
  const page = paginate(rows, args.offset === undefined || args.offset === null ? 0 : args.offset, limit);
  page.conversationId = [...seeds][0] || (members[0] ? mfConversationId(members[0].msgHdr) : null);
  page.timeZone = MF_TIME_ZONE;
  if (scanTruncated) page.scanTruncated = true;
  if (threadTruncated) page.threadTruncated = true;
  return page;
}
/** The messages of one folder without a query, newest first, always as {messages, totalMatches, offset, limit, hasMore}. */
async function mfListFolderMessages(args) {
  if (!args.folderPath) return { error: "folderPath is required" };
  const found = getAccessibleFolder(args.folderPath);
  if (found.error) return found;
  const offset = args.offset === undefined || args.offset === null ? 0 : args.offset;
  const out = await searchMessages("", args.folderPath, args.startDate, args.endDate, args.maxResults, offset, args.sortOrder,
    args.unreadOnly, args.flaggedOnly, args.tag, args.includeSubfolders === true, false, false, args.dedupByMessageId === true);
  if (out && Array.isArray(out.messages)) {
    out.folderPath = args.folderPath;
    out.folderType = mfFolderType(found.folder);
    out.timeZone = MF_TIME_ZONE;
  }
  return out;
}
// END MALRUNAR MAIL FIELDS

