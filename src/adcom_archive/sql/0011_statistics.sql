-- Place within the shortboard, counted from the results themselves. The game's own
-- value (segmentPositionReported) is known to be wrong for some players.
ALTER TABLE lte_player ADD COLUMN segmentPosition INTEGER
    CHECK (segmentPosition IS NULL OR segmentPosition >= 0);

ALTER TABLE lte_player ADD COLUMN segmentPlayerCount INTEGER
    CHECK (segmentPlayerCount IS NULL OR segmentPlayerCount > segmentPosition);

CREATE TABLE game_version (
    gameVersion TEXT PRIMARY KEY,
    -- Events that start on this UTC date or later use this version
    countsFrom TEXT NOT NULL
        CHECK (countsFrom GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')
) STRICT;

CREATE TABLE balance_file (
    balanceFileId INTEGER PRIMARY KEY,
    gameVersion TEXT NOT NULL REFERENCES game_version(gameVersion),
    themeId TEXT NOT NULL,
    sha256 TEXT NOT NULL
        CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    -- The JSON file, compressed with gzip. sha256 is of the uncompressed file
    content BLOB NOT NULL,
    savedAt TEXT NOT NULL,

    -- A file can change without a new game version, so one theme can have several
    UNIQUE (gameVersion, themeId, sha256)
) STRICT;

CREATE TABLE lte_trophy_maximum (
    lteKey INTEGER PRIMARY KEY REFERENCES lte(lteKey) ON DELETE CASCADE,
    maximumMonth INTEGER NOT NULL CHECK (maximumMonth >= 0),
    maximumYear INTEGER NOT NULL CHECK (maximumYear >= maximumMonth),
    maximumNonstop INTEGER NOT NULL CHECK (maximumNonstop >= 0),
    balanceFileId INTEGER NOT NULL REFERENCES balance_file(balanceFileId),
    -- JSON list of the Rev Rushes that overlapped the event
    revRushes TEXT NOT NULL CHECK (json_valid(revRushes)),
    calculatorVersion INTEGER NOT NULL,
    calculatedAt TEXT NOT NULL
) STRICT;
