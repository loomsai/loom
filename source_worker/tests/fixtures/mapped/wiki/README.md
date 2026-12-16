# Recorded results of an open-source wiki's protocol server

These files hold what the server answered through the stand-in channel
(`source_worker/qualification/stand_in_channel.py`) to the calls of the reference mapping
(`source_worker/mappings/wiki.json`). `source_worker/tests/test_mapping_proof.py` replays
them.

The wiki held made-up pages only and was removed after the recording. The recorder
replaced its page names, its user names and its cursor by neutral values. The results
keep the wiki's row numbers (pages, revisions, users) and the times of the changes.
`tools.json` holds the two tool definitions as the server advertises them, parameter
descriptions included, because a mapping pins their digest.

## A page changed twice

The mapping lists the wiki's feed of changes, newest first, so an item is a change and
not a page. The server lists every change of a page: the page that was changed twice,
`doc-0001`, is two items with one id, one on each page of the listing, and
`expected.json` holds it once. The reader makes this of it:

- It yields both items, each with its own change's time as revision and modified time.
- A fetch returns the page's newest revision. Its modified time is that of the item
  listed last for the page, which is the older change.
- The sync engine compares each item's revision with the stored copy's, so an older
  change of a page costs one more fetch in every listing that names it.
- The engine reads the stored copies once a turn. In a turn that uploads the page, an
  older change is compared with the copy from before the upload: unless that copy is
  at the older change's revision, the change also sends one more `put` of the newest
  revision, which counts toward the 40 uploads a turn sends at most.

## Repeat the recording

The server is the npm package `@professional-wiki/mediawiki-mcp-server` at 0.24.0, run
over stdio against a wiki from the container image `mediawiki:1.43`. It needs Docker,
Node.js 22 and the worker package's Python environment.

1. Start the wiki on SQLite under a made-up origin, so that every link it returns is on
   `https://wiki.example.test`:

   ```bash
   docker run -d --name wiki-recording -p 127.0.0.1:28941:80 mediawiki:1.43
   docker exec wiki-recording sh -c 'php maintenance/run.php install --dbtype sqlite \
     --dbpath /var/www/data --server https://wiki.example.test --scriptpath "" \
     --pass "$(head -c 18 /dev/urandom | base64)" "Harbor log" Keeper'
   ```

2. Make the pages: 53 short pages and one long page by one user, then a second change
   of the first page, the last five changes more than a minute after the others, and a
   user with no change. The listing then holds 55 changes on two pages of 50, and the
   listing of what changed in the last minute fits one.

   ```bash
   docker exec -i wiki-recording sh -s <<'SH'
   set -e
   pass="$(head -c 18 /dev/urandom | base64)"
   php maintenance/run.php createAndPromote "Harbor desk" "$pass"
   php maintenance/run.php createAndPromote "Quiet desk" "$pass"
   note() {
     printf 'Berth %s is checked at the start of each watch.\n\nThe lamp, the fenders and the mooring lines are noted in the log.\n' "$1" |
       php maintenance/run.php edit --user "Harbor desk" --summary "Watch note" "Berth note $1"
   }
   for n in $(seq 1 50); do note "$n"; done
   sleep 65
   for n in $(seq 51 53); do note "$n"; done
   awk 'BEGIN { for (i = 1; i <= 2400; i++) printf "Line %d of the tide table: the reading was taken at the outer mark.\n", i }' |
     php maintenance/run.php edit --user "Harbor desk" --summary "Tide table" "Tide table"
   printf 'Berth 1 is checked at the start of each watch.\n\nThe lamp was replaced.\n' |
     php maintenance/run.php edit --user "Harbor desk" --summary "Lamp replaced" "Berth note 1"
   chown -R www-data:www-data /var/www/data
   SH
   ```

3. Install the server in an empty directory and write its `config.json` there:

   ```bash
   npm install @professional-wiki/mediawiki-mcp-server@0.24.0
   ```

   ```json
   {
     "defaultWiki": "wiki.example.test",
     "uploadDirs": [],
     "wikis": {
       "wiki.example.test": {
         "sitename": "Harbor log",
         "server": "http://localhost:28941",
         "articlepath": "/index.php",
         "scriptpath": "",
         "token": null,
         "private": false
       }
     }
   }
   ```

4. Record from the repository root. `MCP_TRUSTED_HOSTS` lets the server read the wiki's
   own origin from a local address. `MCP_CONTENT_MAX_BYTES` lowers the size at which the
   server cuts a page from its default of 75,000 bytes, so that the cut page's file
   stays small; the result has the same members at either size.

   ```bash
   CONFIG=<directory>/config.json MCP_TRUSTED_HOSTS=localhost:28941 MCP_CONTENT_MAX_BYTES=4096 \
   RECORD_SERVER_COMMAND='["node", "<directory>/node_modules/@professional-wiki/mediawiki-mcp-server/dist/index.js"]' \
   python source_worker/qualification/record_mapped.py \
     --caller stand_in_channel:local --mapping source_worker/mappings/wiki.json \
     --out source_worker/tests/fixtures/mapped/wiki \
     --scope "Harbor desk" --empty-scope "Quiet desk" --document "Berth note 1" \
     --missing "Berth note 404" --truncated "Tide table"
   ```

5. Run `make format`, then remove the wiki: `docker rm -f -v wiki-recording`.

A recording made again holds other times and row numbers, so `expected.json` and the
`since` argument of `list_changed.json` change with it.
