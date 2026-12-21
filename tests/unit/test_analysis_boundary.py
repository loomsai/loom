"""The analysis boundary as written: grants, policies and profile come from
the one allowlist, and every allowlisted table is one erasure reaches."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.sql_literal import sql_string
from server.erasure.store import census
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.store import analysis as store
from server.observability.store.event_reads import MASKED_EVENT_COLUMNS
from server.settings import Settings
from server.settings.catalog import LOOM_PROFILES
from tests.unit import clickhouse_local

CAPS = boundary.Caps(
    max_execution_s=10,
    max_rows_to_read=1000,
    max_memory_bytes=10_000,
    max_result_rows=50,
    max_result_bytes=100_000,
    max_concurrent=4,
    max_threads=2,
)
KEY = bytes(range(32))
NAMES = boundary.SettingNames("SQL_")
SQL = boundary.entity_sql(
    "`loom`", NAMES, "pw-current", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS
)


def _grants() -> dict[str, list[str]]:
    out = {}
    for stmt in SQL:
        m = re.match(r"GRANT SELECT\((.*)\) ON `loom`\.(\w+) TO `loom_analyst`$", stmt)
        if m:
            out[m.group(2)] = m.group(1).split(", ")
    return out


def _policies(name: str) -> dict[str, str]:
    out = {}
    for stmt in SQL:
        m = re.match(rf"CREATE ROW POLICY OR REPLACE `{name}` ON `loom`\.(\w+) (.*)$", stmt)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def test_grants_are_the_allowlist_and_the_canary() -> None:
    expected = {t.name: [c.name for c in t.columns] for t in boundary.TABLES}
    expected[boundary.CANARY_TABLE] = ["id"]
    assert _grants() == expected


def test_the_digest_is_pinned_at_version_11() -> None:
    # A change to a grant, policy, or view needs a new version and digest.
    assert (
        boundary.ENTITY_VERSION,
        boundary.structure_digest(MASKED_EVENT_COLUMNS),
    ) == (11, "6eed8b6a7f69feeae7988130b07ede55")


def _main_profile(sql: list[str]) -> list[str]:
    """The SETTINGS list of each statement that writes the main profile: its CREATE, the
    pins' ALTER and the stamp's ALTER."""
    profile = rf"(?:CREATE|ALTER) SETTINGS PROFILE (?:IF NOT EXISTS )?`{boundary.ANALYST_USER}` "
    return [m[1] for s in sql if (m := re.match(rf"{profile}SETTINGS (.*)", s))]


def test_the_main_profile_inherits_the_operators_profile_first() -> None:
    # Every later element wins, so Loom's pins and caps override the operator's profile;
    # each ALTER replaces the whole list, so each one carries it.
    inheriting = boundary.entity_sql(
        "`loom`", NAMES, "pw", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS, inherit="work"
    )
    written = _main_profile(inheriting)
    assert len(written) == 3
    assert all(s.startswith("INHERIT 'work', readonly = 2 CONST") for s in written)
    assert not any("INHERIT" in s for s in _main_profile(SQL))
    # The caps profile still inherits Loom's main profile alone.
    assert boundary.caps_sql(NAMES, CAPS) == [
        s for s in inheriting if f"`{boundary.CAPS_PROFILE}`" in s
    ]


def test_a_changed_operator_profile_rewrites_the_entities_at_the_same_version() -> None:
    digest = boundary.entity_digest(NAMES, SQL)
    inheriting = boundary.entity_digest(
        NAMES,
        boundary.entity_sql(
            "`loom`", NAMES, "pw", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS, inherit="work"
        ),
    )
    v = boundary.ENTITY_VERSION
    assert inheriting != digest
    assert boundary.needs_rewrite(boundary.Stored(v, digest), inheriting)
    # A newer build's entities stay, whatever they inherit.
    assert not boundary.needs_rewrite(boundary.Stored(v + 1, "other"), inheriting)


def test_a_missing_operator_profile_is_named_by_its_setting() -> None:
    text = "There is no settings profile `work` in `user directories`."
    cause, fix = boundary.error_cause(180, "THERE_IS_NO_PROFILE", text, profile="work")
    assert cause == (
        "Code 180 (THERE_IS_NO_PROFILE): the settings profile named by "
        "LOOM_CH_PROFILE_ANALYST does not exist in ClickHouse"
    )
    assert fix == ""
    # Another profile missing (Loom's own caps profile) is not the operator's, nor is a
    # profile named like a word of the message.
    caps = "There is no settings profile `work_caps` in `user directories`."
    for missing, profile in ((caps, "work"), (caps, "user"), (caps, "profile"), (text, "")):
        assert boundary.error_cause(180, "THERE_IS_NO_PROFILE", missing, profile=profile) == (
            "Code 180 (THERE_IS_NO_PROFILE)",
            "",
        )


def test_the_settings_refuse_every_profile_loom_writes() -> None:
    # Settings may not import the insights domain, so they list the names themselves.
    assert LOOM_PROFILES == {boundary.ANALYST_USER, boundary.CAPS_PROFILE, *surface.PROFILES}
    for field in ("ch_profile_analyst", "ch_profile_live"):
        assert getattr(Settings(_env_file=None, **{field: "analyst_work"}), field) == "analyst_work"  # type: ignore[call-arg]
        for name in sorted(LOOM_PROFILES):
            with pytest.raises(PydanticValidationError, match=f"{field} names a settings profile"):
                Settings(_env_file=None, **{field: name})  # type: ignore[call-arg]
        # The name goes into SQL as a string literal: a plain identifier only.
        for name in ("a b", "x'y", "a" * 65):
            with pytest.raises(PydanticValidationError, match="should match pattern"):
                Settings(_env_file=None, **{field: name})  # type: ignore[call-arg]


def test_documents_grants_name_no_text_column() -> None:
    # A count groups by a document's tags, source link and date. Its text stays with
    # knowledge.search: `metadata` is JSON the writer fills, and `content_preview` is
    # the first characters of the text.
    granted = set(_grants()["documents"])
    assert {"tags", "source_link", "dated_at"} <= granted
    assert not granted & {"content", "content_preview", "metadata", "description", "access_json"}


def test_the_pins_come_after_every_policy_and_before_every_grant() -> None:
    # An older profile keeps the log off while a policy may still hold the pads in clear.
    pins = next(
        i for i, s in enumerate(SQL) if s.startswith("ALTER SETTINGS PROFILE `loom_analyst`")
    )
    policies = [i for i, s in enumerate(SQL) if s.startswith("CREATE ROW POLICY")]
    grants = [i for i, s in enumerate(SQL) if s.startswith("GRANT ")]
    assert max(policies) < pins < min(grants)


def test_the_canary_policy_is_the_last_policy() -> None:
    policies = [s for s in SQL if s.startswith("CREATE ROW POLICY")]
    assert f".{boundary.CANARY_TABLE} " in policies[-1]
    assert "USING org = toString(getSetting('SQL_loom_org'))" in policies[-1]


def test_policies_come_before_grants_and_revokes_after() -> None:
    kinds = [s.split(" ", 1)[0] for s in SQL]
    table_policies = [
        i
        for i, s in enumerate(SQL)
        if s.startswith("CREATE ROW POLICY") and f".{boundary.CANARY_TABLE} " not in s
    ]
    first_grant = kinds.index("GRANT")
    assert max(table_policies) < first_grant
    assert not any(s.startswith("REVOKE ALL") for s in SQL)
    assert not any(s.startswith("DROP ROW POLICY") for s in SQL)
    assert all(s.startswith("GRANT SELECT(") for s in SQL if s.startswith("GRANT"))


def test_every_grant_and_role_outside_the_allowlist_is_revoked_before_the_grants() -> None:
    def grant(access: str, database: str, table: str, column: str, home: bool) -> boundary.Grant:
        return boundary.Grant(access, database, table, column, home)

    held = frozenset(
        {
            grant("SELECT", "loom", "memory", "org", True),
            grant("SELECT", "loom", "memory", "value", True),
            # A whole allowlisted table: its revoke also takes the column grants.
            grant("SELECT", "loom", "memory", "", True),
            grant("SELECT", "loom", "signing_keys", "", True),
            grant("SELECT", "other", "memory", "org", False),
            grant("SHOW TABLES", "loom", "", "", True),
            grant("SELECT", "", "", "", False),
        }
    )
    sql = boundary.entity_sql(
        "`loom`",
        NAMES,
        "pw",
        KEY,
        CAPS,
        held,
        frozenset({"bi_reader"}),
        event_columns=MASKED_EVENT_COLUMNS,
    )
    revokes = [s for s in sql if s.startswith("REVOKE")]
    assert sorted(revokes) == sorted(
        [
            "REVOKE SELECT ON `loom`.agent_events FROM `loom_analyst`",
            "REVOKE SELECT ON `loom`.agent_events_private FROM `loom_analyst`",
            "REVOKE SELECT(`value`) ON `loom`.`memory` FROM `loom_analyst`",
            "REVOKE SELECT ON `loom`.`memory` FROM `loom_analyst`",
            "REVOKE SELECT ON `loom`.`signing_keys` FROM `loom_analyst`",
            "REVOKE SELECT(`org`) ON `other`.`memory` FROM `loom_analyst`",
            "REVOKE SHOW TABLES ON `loom`.* FROM `loom_analyst`",
            "REVOKE SELECT ON *.* FROM `loom_analyst`",
            "REVOKE `bi_reader` FROM `loom_analyst`",
        ]
    )
    grants = [i for i, s in enumerate(sql) if s.startswith("GRANT")]
    assert max(sql.index(r) for r in revokes) < min(grants)
    policies = [i for i, s in enumerate(sql) if s.startswith("CREATE ROW POLICY")]
    assert max(sql.index(r) for r in revokes) > max(policies[:-1])


def test_every_other_users_policy_is_written_before_the_analysts() -> None:
    for name in [
        *(t.name for t in boundary.policy_tables()),
        *boundary.REFUSED_TABLES,
        boundary.CANARY_TABLE,
    ]:
        others = next(
            i
            for i, s in enumerate(SQL)
            if f"`{boundary.OTHERS_POLICY_NAME}` ON `loom`.{name} " in s
        )
        scoped = next(
            i for i, s in enumerate(SQL) if f"`{boundary.POLICY_NAME}` ON `loom`.{name} " in s
        )
        assert others < scoped, name


def test_the_caps_profile_carries_its_own_digest() -> None:
    caps_sql = boundary.caps_sql(NAMES, CAPS)
    assert all(boundary.caps_digest(CAPS) in s for s in caps_sql)
    other = boundary.Caps(**{**CAPS.__dict__, "max_threads": 3})
    assert boundary.caps_digest(other) != boundary.caps_digest(CAPS)


def test_the_payload_counts_bytes_as_clickhouse_length_does() -> None:
    assert boundary.scope_payload("é", "a", 1, "q") == "2:é1:a1:1q"


def test_a_private_table_keeps_a_policy_that_reads_nothing(monkeypatch) -> None:
    monkeypatch.setattr(boundary, "REFUSED_TABLES", ("old_table",))
    sql = boundary.entity_sql("`loom`", NAMES, "pw", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS)
    assert (
        "CREATE ROW POLICY OR REPLACE `loom_analyst_scope` ON `loom`.old_table "
        "AS permissive FOR SELECT USING 0 TO `loom_analyst`"
    ) in sql
    others = (
        "CREATE ROW POLICY OR REPLACE `loom_analyst_others` ON `loom`.old_table "
        "AS permissive FOR SELECT USING 1 TO ALL EXCEPT `loom_analyst`"
    )
    assert sql.index(others) < sql.index(
        "CREATE ROW POLICY OR REPLACE `loom_analyst_scope` ON `loom`.old_table "
        "AS permissive FOR SELECT USING 0 TO `loom_analyst`"
    )
    assert not any("ON `loom`.old_table TO" in s for s in sql if s.startswith("GRANT"))


def test_every_table_policy_carries_scope_signature_and_live_predicate() -> None:
    scoped = _policies(boundary.POLICY_NAME)
    for t in boundary.policy_tables():
        policy = scoped[t.name]
        assert policy.startswith(f"AS permissive FOR SELECT USING ({t.live}) AND org = ")
        assert "has(splitByChar(',', toString(getSetting('SQL_loom_ns'))), namespace)" in policy
        assert policy.endswith("TO `loom_analyst`")


def test_other_users_keep_reading_every_table() -> None:
    # The canary too: once it has the analyst's policy, every other user would read none of
    # its rows.
    others = _policies(boundary.OTHERS_POLICY_NAME)
    assert set(others) == {t.name for t in boundary.policy_tables()} | set(
        boundary.REFUSED_TABLES
    ) | {boundary.CANARY_TABLE}
    assert set(others.values()) == {"AS permissive FOR SELECT USING 1 TO ALL EXCEPT `loom_analyst`"}


def test_the_foreign_policy_check_looks_on_every_table_the_others_policy_widens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boundary, "REFUSED_TABLES", ("old_table",))
    sql = boundary.entity_sql("`loom`", NAMES, "pw", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS)
    head = rf"CREATE ROW POLICY OR REPLACE `{boundary.OTHERS_POLICY_NAME}` ON `loom`\.(\w+) "
    widened = {m.group(1) for s in sql if (m := re.match(head, s))}
    assert widened == set(boundary.others_policy_tables())
    assert {"old_table", boundary.CANARY_TABLE} <= widened
    check = store.foreign_policies_sql("'loom'")
    for table in widened:
        assert sql_string(table) in check, table


def test_tombstoning_tables_are_read_live() -> None:
    # A writer's own delete tombstones its row, which stays in the table until an erasure
    # deletes it; the policy must hide it. The analyst reads live versions only.
    live = {t.name: t.live for t in boundary.TABLES}
    assert live["memory"] == live["memory_record_conflicts"] == "tombstoned_at IS NULL"
    assert live["documents"] == "superseded_at IS NULL"


def test_every_allowlisted_table_is_reached_by_erasure() -> None:
    classified = census.classified_tables()
    for t in boundary.TABLES:
        table = "agent_events" if t.name in boundary.EVENT_VIEWS else t.name
        assert f"loom.{table}" in classified, table
    assert classified["loom.analysis_secrets"] == "no_memory_content"


def test_no_entity_statement_changes_what_cloud_pins() -> None:
    # ClickHouse Cloud pins how its users' queries are logged and refuses a
    # profile or a statement that changes it; the text is cut from the log instead.
    pinned = re.compile(r"\blog_(queries|queries_probability|query_settings|queries_min_type)\s*=")
    assert not any(pinned.search(stmt) for stmt in SQL)


def test_entity_statements_are_sent_with_their_text_cut_from_the_log() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    class _Client:
        async def query_all(self, sql: str, **_: object) -> list[dict[str, str]]:
            assert sql == "SHOW CREATE ROW POLICIES ON loom.*"
            return []

        async def execute(self, sql: str, settings: dict[str, object], **_: object) -> None:
            sent.append((sql, settings))

    names = boundary.SettingNames("SQL_")
    asyncio.run(store.write_entities(SQL, names=names, ch=_Client()))  # type: ignore[arg-type]
    assert [sql for sql, _ in sent] == SQL
    cut = {"log_queries_cut_to_length": 1, "log_formatted_queries": 0}
    empty_scope = {names.org: "", names.ns: "", names.exp: "0", names.sig: ""}
    assert all(settings == {**cut, **empty_scope} for _, settings in sent)
    # The defaults affect DDL analysis, never the stored view's request-time scope.
    view = next(sql for sql in SQL if sql.startswith("CREATE OR REPLACE VIEW"))
    assert "getSetting('SQL_loom_org')" in view
    assert " SETTINGS " not in view


def test_analyst_grant_refuses_a_foreign_policy_even_with_empty_system_metadata() -> None:
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    ch.query_all.return_value = [
        {"statement": "CREATE ROW POLICY foreign ON loom.memory FOR SELECT USING 0 TO ALL"}
    ]
    grant = "GRANT SELECT(org) ON `loom`.memory TO `loom_analyst`"

    with pytest.raises(RuntimeError, match="unverified row policies"):
        asyncio.run(store.write_entities([grant], names=NAMES, ch=ch))

    ch.query_all.assert_awaited_once_with(
        "SHOW CREATE ROW POLICIES ON loom.*", settings=boundary.LOG_TEXT_CUT
    )
    ch.execute.assert_not_awaited()


def test_profile_pins_what_a_statement_could_widen() -> None:
    # The pins live in the main profile, the caps in the caps profile it carries.
    profile = " ".join(s for s in SQL if "SETTINGS PROFILE" in s)
    assert "INHERIT 'loom_analyst'" in profile
    for pinned in (
        "readonly = 2 CONST",
        "final = 1 CONST",
        "apply_row_policy_after_final = 1 CONST",
        "log_queries_cut_to_length = 1 CONST",
        "log_formatted_queries = 0 CONST",
        "use_query_cache = 0 CONST",
        "read_overflow_mode = 'throw' CONST",
        "result_overflow_mode = 'throw' CONST",
        "max_execution_time = 10 MIN 0.1 MAX 10",
        "max_rows_to_read = 1000 MIN 1 MAX 1000",
        "max_result_rows = 51 MIN 1 MAX 51",
        "max_threads = 2 MIN 1 MAX 2",
        "send_logs_level = 'none' CONST",
        "format_display_secrets_in_show_and_select = 0 CONST",
        "use_query_condition_cache = 0 CONST",
    ):
        assert pinned in profile, pinned


def test_one_password_and_one_key() -> None:
    user = next(s for s in SQL if s.startswith("CREATE USER"))
    assert user.endswith("IDENTIFIED WITH sha256_password BY 'pw-current'")
    assert all(s.endswith("TO `loom_analyst`") for s in boundary.caps_sql(NAMES, CAPS))
    policy = _policies(boundary.POLICY_NAME)["memory"]
    assert policy.count("hex(SHA256(concat(decrypt(") == 1


def test_the_digest_leaves_out_the_key_which_never_changes() -> None:
    other = boundary.entity_sql(
        "`loom`", NAMES, "pw-other", bytes(32), CAPS, event_columns=MASKED_EVENT_COLUMNS
    )
    assert boundary.entity_digest(NAMES, other) == boundary.entity_digest(NAMES, SQL)
    assert KEY.hex() not in SQL[-1]


def test_needs_rewrite() -> None:
    digest = boundary.entity_digest(NAMES, SQL)
    v = boundary.ENTITY_VERSION
    assert boundary.needs_rewrite(None, digest)
    assert boundary.needs_rewrite(boundary.Stored(v - 1, digest), digest)
    assert not boundary.needs_rewrite(boundary.Stored(v + 1, "other"), digest)
    assert boundary.needs_rewrite(boundary.Stored(v, "other"), digest)
    assert not boundary.needs_rewrite(boundary.Stored(v, digest), digest)


def test_signature_is_hmac_sha256_of_the_length_prefixed_scope() -> None:
    key = KEY
    settings = boundary.scope_settings(NAMES, key, "acme", ["b", "a", "a"], 1700000000, "qid-1")
    assert settings["SQL_loom_ns"] == "a,b"
    payload = b"4:acme3:a,b10:1700000000qid-1"
    assert settings["SQL_loom_sig"] == hmac.new(key, payload, hashlib.sha256).hexdigest().upper()
    assert settings["query_id"] == "qid-1"
    # Moving a character between the org and the namespaces changes the payload.
    assert boundary.scope_payload("acm", "ea,b", 1, "q") != boundary.scope_payload(
        "acme", "a,b", 1, "q"
    )
    # So does moving one between the expiry and the query id.
    assert boundary.scope_payload("o", "n", 12, "3q") != boundary.scope_payload("o", "n", 123, "q")


def test_the_policy_signs_the_query_id_clickhouse_gives_the_statement() -> None:
    # A signature read inside one statement and sent with another reads nothing.
    assert "initialQueryID()" in boundary.signature_filter(NAMES, KEY)


def test_wrapper_drops_one_semicolon_ends_a_comment_and_asks_one_row_more() -> None:
    assert boundary.wrap_statement("SELECT 1 -- note;", 10) == (
        "SELECT * FROM (\nSELECT 1 -- note\n) LIMIT 11"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_policy_computes_the_signature_loom_signs() -> None:
    payload = boundary.scope_payload("acme", "a,b", 123, "qid-1")
    rows = clickhouse_local.run([], f"SELECT {boundary._hmac_sql(KEY, sql_string(payload))} AS s")
    assert rows == [{"s": boundary.sign_scope(KEY, "acme", "a,b", 123, "qid-1")}]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_error_that_quotes_the_policy_quotes_no_key() -> None:
    # The probe's unsigned read is refused with an error quoting the policy,
    # and ClickHouse logs that error in system.query_log.
    scope = "SELECT 'acme' AS org, 'a' AS namespace"
    with pytest.raises(AssertionError) as raised:
        clickhouse_local.run(
            [], f"SELECT 1 FROM ({scope}) WHERE {boundary.policy_filter(NAMES, KEY)}"
        )
    error = str(raised.value)
    assert "UNKNOWN_SETTING" in error
    assert "[HIDDEN]" in error
    assert "unhex(" not in error
    for spelling in boundary.key_spellings(KEY):
        assert spelling.lower() not in error.lower(), spelling


def test_a_key_literal_is_cut_out_of_a_policy_escaped_or_not() -> None:
    # Health and the refusal check cut the key out of ClickHouse's error text, which can
    # quote a policy with its quotes escaped.
    plain = boundary.policy_filter(NAMES, KEY)
    for text in (plain, plain.replace("'", "\\'")):
        cut = boundary.KEY_LITERAL.sub("unhex(…)", text).lower()
        for spelling in boundary.key_spellings(KEY):
            assert spelling.lower() not in cut, spelling


def test_policy_reads_every_setting_as_a_string() -> None:
    # A typed override (SQL_loom_ns = 5) would make the policy throw, and the
    # error would quote the policy, key included.
    policy = _policies(boundary.POLICY_NAME)["memory"]
    assert policy.count("getSetting(") == policy.count("toString(getSetting(")


def test_the_stamp_is_written_last() -> None:
    assert SQL[-1].startswith("ALTER SETTINGS PROFILE `loom_analyst` SETTINGS ")
    assert NAMES.digest in SQL[-1]
    assert all(NAMES.digest not in s for s in SQL[:-1])


def test_a_cloud_prefix_names_every_setting_the_entities_and_the_scope_use() -> None:
    # ClickHouse Cloud takes custom settings under custom_, not SQL_.
    cloud = boundary.SettingNames("custom_")
    sql = " ".join(
        boundary.entity_sql("`loom`", cloud, "pw", KEY, CAPS, event_columns=MASKED_EVENT_COLUMNS)
    )
    assert "SQL_" not in sql
    for name in (cloud.org, cloud.ns, cloud.exp, cloud.sig, cloud.version, cloud.digest):
        assert name in sql, name
    assert cloud.caps_digest in " ".join(boundary.caps_sql(cloud, CAPS))
    scope = boundary.scope_settings(cloud, KEY, "acme", ["a"], 1700000000, "qid-1")
    assert set(scope) == {cloud.org, cloud.ns, cloud.exp, cloud.sig, "query_id"}


def test_the_setting_prefix_is_the_first_one_the_server_takes() -> None:
    class _Server:
        def __init__(self, takes: set[str]) -> None:
            self.takes = takes

        async def execute(self, sql: str, settings: dict[str, object], **_: object) -> None:
            (name,) = settings
            if not any(name.startswith(p) for p in self.takes):
                raise RuntimeError(f"Code: 115. DB::Exception: Setting {name} is unknown")

    for takes, found in (
        ({"SQL_"}, "SQL_"),
        ({"custom_"}, "custom_"),
        # A server that takes both keeps SQL_, as it always has.
        ({"SQL_", "custom_"}, "SQL_"),
        (set(), None),
    ):
        assert asyncio.run(store.setting_prefix(ch=_Server(takes))) == found  # type: ignore[arg-type]


def test_a_prefix_probe_with_no_answer_raises() -> None:
    # No answer is not "none of the prefixes": the caller must not guess.
    class _Down:
        async def execute(self, *_: object, **__: object) -> None:
            raise TimeoutError("read timed out")

    with pytest.raises(TimeoutError):
        asyncio.run(store.setting_prefix(ch=_Down()))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("code", "name", "text", "cause", "own_fix"),
    [
        (
            36,
            "BAD_ARGUMENTS",
            "Invalid password. The password should: ...",
            "password policy",
            True,
        ),
        (36, "BAD_ARGUMENTS", "Unknown format", "Code 36 (BAD_ARGUMENTS)", False),
        (497, "ACCESS_DENIED", "Not enough privileges", "a privilege the statement needs", False),
        (180, None, "There is no settings profile", "Code 180", False),
    ],
)
def test_a_clickhouse_error_reads_as_its_code_name_and_known_cause(
    code: int, name: str | None, text: str, cause: str, own_fix: bool
) -> None:
    shown, fix = boundary.error_cause(code, name, text)
    assert cause in shown and text not in shown
    assert bool(fix) is own_fix


def test_insights_event_grants_need_only_the_loom_policy_catalog() -> None:
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    ch.query_all.return_value = []
    statements = boundary.entity_sql(
        "`loom`",
        NAMES,
        "pw",
        KEY,
        CAPS,
        frozenset({boundary.Grant("SELECT", "loom", "agent_events", "org", True)}),
        event_columns=MASKED_EVENT_COLUMNS,
    )

    asyncio.run(store.write_entities(statements, names=NAMES, ch=ch))

    ch.query_all.assert_awaited_once_with(
        "SHOW CREATE ROW POLICIES ON loom.*", settings=boundary.LOG_TEXT_CUT
    )
    assert "REVOKE SELECT ON `loom`.agent_events FROM `loom_analyst`" in statements
    assert set(_grants()).isdisjoint({"agent_events", "agent_events_private"})
    assert set(boundary.EVENT_VIEWS) <= set(_grants())
    assert not any(s.startswith("ALTER USER") for s in statements)


@pytest.mark.parametrize("table", boundary.EVENT_STORAGE_TABLES)
def test_writer_refuses_physical_event_grants(table: str) -> None:
    from unittest.mock import AsyncMock

    ch = AsyncMock()
    grant = f"GRANT SELECT(org) ON `loom`.{table} TO `loom_analyst`"

    with pytest.raises(ValueError, match="outside the allowlist"):
        asyncio.run(store.write_entities([grant], names=NAMES, ch=ch))

    ch.execute.assert_not_awaited()
