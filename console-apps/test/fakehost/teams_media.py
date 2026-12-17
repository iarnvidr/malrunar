"""Stand-in for the host's `teams_media` module: the call states in which a call is going on."""
CALL_STATES = frozenset({"prejoin", "incoming", "ringing", "connecting", "connected"})
