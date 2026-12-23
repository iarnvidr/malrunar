"""The edits that wire mail-fields.js into the Thunderbird MCP add-on's mcp_server/api.js (used by apply.py).

The logic is in mail-fields.js. These edits only connect it: the block is inserted next to `paginate`, every page of
search results is decorated, getMessage gets the same fields, two tools are added (getThread, listFolderMessages) and
`envelope` is accepted by searchMessages and getRecentMessages. Nothing existing is renamed, removed or reshaped.
Each anchor must occur exactly once, or the build fails.
"""

PAGINATE = "            function paginate(results, offset, effectiveLimit) {\n"
PAGE = ("              const page = results.slice(effectiveOffset, effectiveOffset + effectiveLimit).map(r => {\n"
        "                delete r._dateTs;\n"
        "                return r;\n"
        "              });\n")
GET_MESSAGE_FIELDS = ("                      date: msgHdr.date ? new Date(msgHdr.date / 1000).toISOString() : null,\n"
                      "                      tags: msgTags,\n"
                      "                      body,\n")
DISPATCH_SEARCH = ('                  return await searchMessages(args.query || "", args.folderPath, args.startDate, args.endDate, '
               'args.maxResults, args.offset, args.sortOrder, args.unreadOnly, args.flaggedOnly, args.tag, '
               'args.includeSubfolders, args.countOnly, args.searchBody, args.dedupByMessageId);\n')
DISPATCH_RECENT = ("                  return getRecentMessages(args.folderPath, args.daysBack, args.maxResults, args.offset, "
               "args.unreadOnly, args.flaggedOnly, args.includeSubfolders);\n")
DISPATCH_GET_MESSAGE = ('                case "getMessage":\n'
                    '                  return await getMessage(')
TOOL_GET_MESSAGE = '      {\n        name: "getMessage",\n'
SEARCH_DESCRIPTION = ('        description: "Search message headers and return IDs/folder paths you can use with getMessage to read '
                      'full email content",\n')
SEARCH_DEDUP_PROPERTY = '            dedupByMessageId: { type: "boolean", description: "If false, return every folder/label location'
RECENT_SUBFOLDERS_PROPERTY = ('            includeSubfolders: { type: "boolean", description: "If false, only return messages from the '
                              'specified folder')
GET_MESSAGE_DESCRIPTION = '        description: "Read the full content of an email message by its ID",\n'

FIELDS_TEXT = ("Every message also carries dateLocal (the same instant in {TIME_ZONE} with its UTC offset; `date` is always UTC), "
               "folderType (inbox, sent, drafts, trash, junk, archive, templates, queue or folder), isDraft, isSent, fromMe, "
               "answered, forwarded and conversationId (equal for all messages of a conversation, in any folder). "
               "isSent is true in a Sent folder, or for a message written by the account's own identity outside Drafts, "
               "Deleted Items, Junk, Templates and the Outbox; in Deleted Items a message of yours can be a deleted sent mail or an "
               "unsent draft, so isSent is false there (use getThread to look for the copy in Sent).")
ENVELOPE_TEXT = ("If true, always return {messages, totalMatches, offset, limit, hasMore} (also without offset), plus bodySearched, "
                 "previewOnly and searchScope when a text query was given, so a result never depends on whether offset was passed. "
                 "Default false: the shape is unchanged.")

NEW_TOOLS = '''      {
        name: "getThread",
        group: "messages", crud: "read",
        title: "Get Conversation",
        description: "Return every message of one conversation across all folders, Sent, Drafts and Deleted Items included, oldest first, as {messages, totalMatches, offset, limit, hasMore, conversationId, timeZone}. Messages are grouped by their Message-ID/References/In-Reply-To headers (replies that lost them are matched by subject when they are marked as replies). Identify the conversation by conversationId (from any search result) or by messageId plus folderPath. Each message has the fields described under searchMessages (dateLocal, folderType, isDraft, isSent, answered, forwarded, conversationId). A copy that exists in several folders is listed once per folder unless dedupByMessageId is true. Use it to find out whether a reply was really sent.",
        inputSchema: {
          type: "object",
          properties: {
            conversationId: { type: "string", description: "The conversationId of any message in the conversation (from searchMessages, getRecentMessages, listFolderMessages or getMessage)" },
            messageId: { type: "string", description: "Alternative to conversationId: the message ID of any message in the conversation" },
            folderPath: { type: "string", description: "With messageId: the folder URI of that message. With conversationId only: limit the scan to this folder and its subfolders (default: every folder)" },
            sortOrder: { type: "string", description: "Date sort order: asc (oldest first, default) or desc" },
            maxResults: { type: "number", description: "Maximum number of results to return (default 50, max 200)" },
            offset: { type: "number", description: "Number of results to skip (default 0)" },
            dedupByMessageId: { type: "boolean", description: "If true, list a message that exists in several folders once and name the other folders in dupLocations. Default: false." },
          },
          required: [],
        },
      },
      {
        name: "listFolderMessages",
        group: "messages", crud: "read",
        title: "List Folder Messages",
        description: "List the messages of one folder without a search query, newest first, as {messages, totalMatches, offset, limit, hasMore, folderPath, folderType, timeZone}. Subfolders are not included unless includeSubfolders is true, and a message that exists in several folders is not collapsed unless dedupByMessageId is true. Use it to read Sent Items or Drafts. Messages have the fields described under searchMessages.",
        inputSchema: {
          type: "object",
          properties: {
            folderPath: { type: "string", description: "Folder URI (from listFolders)" },
            startDate: { type: "string", description: "Only messages on or after this ISO 8601 date" },
            endDate: { type: "string", description: "Only messages on or before this ISO 8601 date. Date-only strings include the full day." },
            maxResults: { type: "number", description: "Maximum number of results to return (default 50, max 200)" },
            offset: { type: "number", description: "Number of results to skip for pagination (default 0)" },
            sortOrder: { type: "string", description: "Date sort order: asc (oldest first) or desc (newest first, default)" },
            unreadOnly: { type: "boolean", description: "Only return unread messages (default: false)" },
            flaggedOnly: { type: "boolean", description: "Only return flagged/starred messages (default: false)" },
            tag: { type: "string", description: "Only messages with this tag keyword" },
            includeSubfolders: { type: "boolean", description: "If true, also list the subfolders. Default: false." },
            dedupByMessageId: { type: "boolean", description: "If true, collapse a message that exists in several folders into one row. Default: false." },
          },
          required: ["folderPath"],
        },
      },
'''

NEW_CASES = '''                case "getThread":
                  return getThread(args);
                case "listFolderMessages":
                  return await mfListFolderMessages(args);
'''


def replace_once(text, old, new, what):
    if text.count(old) != 1:
        raise ValueError(f"Mail fields: anchor for {what} is missing or ambiguous in api.js")
    return text.replace(old, new, 1)


def apply(api, helper, time_zone):
    helper = helper.replace("@TIME_ZONE@", time_zone)
    fields_text = FIELDS_TEXT.replace("{TIME_ZONE}", time_zone)
    api = replace_once(api, PAGINATE, helper + PAGINATE, "paginate")
    api = replace_once(api, PAGE, PAGE + "              mfDecoratePage(page);\n", "the page of results")
    api = replace_once(api, GET_MESSAGE_FIELDS,
                       GET_MESSAGE_FIELDS.replace("                      body,\n",
                                                  "                      ...mfMessageFields(msgHdr, msgHdr.folder),\n"
                                                  "                      body,\n"), "getMessage fields")
    api = replace_once(
        api, DISPATCH_SEARCH,
        DISPATCH_SEARCH.replace("return await searchMessages(", "return mfAnnotateSearch(await searchMessages(")
        .replace("args.maxResults, args.offset,", "args.maxResults, mfOffsetFor(args),")
        .replace("args.dedupByMessageId);", "args.dedupByMessageId), args);"), "the searchMessages call")
    api = replace_once(
        api, DISPATCH_RECENT,
        DISPATCH_RECENT.replace("return getRecentMessages(", "return mfAnnotateSearch(getRecentMessages(")
        .replace("args.maxResults, args.offset,", "args.maxResults, mfOffsetFor(args),")
        .replace("args.includeSubfolders);", "args.includeSubfolders), {});"), "the getRecentMessages call")
    api = replace_once(api, DISPATCH_GET_MESSAGE, NEW_CASES + DISPATCH_GET_MESSAGE, "the getMessage case")
    api = replace_once(api, TOOL_GET_MESSAGE, NEW_TOOLS + TOOL_GET_MESSAGE, "the getMessage tool")
    api = replace_once(
        api, SEARCH_DESCRIPTION,
        SEARCH_DESCRIPTION.replace('content",', 'content. Dates: `date` is UTC (ISO 8601 with Z). ' + fields_text.replace('"', "'") + '",'),
        "the searchMessages description")
    api = replace_once(
        api, SEARCH_DEDUP_PROPERTY,
        '            envelope: { type: "boolean", description: "' + ENVELOPE_TEXT.replace('"', "'") + '" },\n' + SEARCH_DEDUP_PROPERTY,
        "the searchMessages envelope property")
    api = replace_once(
        api, RECENT_SUBFOLDERS_PROPERTY,
        '            envelope: { type: "boolean", description: "If true, always return {messages, totalMatches, offset, limit, hasMore}, '
        'also without offset. Default false: the shape is unchanged." },\n' + RECENT_SUBFOLDERS_PROPERTY,
        "the getRecentMessages envelope property")
    api = replace_once(
        api, GET_MESSAGE_DESCRIPTION,
        GET_MESSAGE_DESCRIPTION.replace('ID",', 'ID. `date` is UTC; dateLocal is ' + time_zone + '. ' + fields_text.replace('"', "'") + '",'),
        "the getMessage description")
    for marker in ("BEGIN MALRUNAR MAIL FIELDS", "END MALRUNAR MAIL FIELDS", "mfDecoratePage(page);", "...mfMessageFields(",
                   "mfAnnotateSearch(await searchMessages(", "mfAnnotateSearch(getRecentMessages(", 'case "getThread":',
                   'name: "listFolderMessages"', "envelope: { type"):
        if marker not in api:
            raise ValueError(f"Mail fields marker missing: {marker}")
    return api
