"""
Test Word-Order-Independent Directory Lookup
============================================
Regression tests for issue #40: a name typed in a different word order, with
an honorific, or with initials written as "V." must resolve to the stored
directory record — "V Sunitha", "Prof Sunitha" and "Dr. V. Sunitha" all name
"Sunitha v" — and must resolve as an exact match, with no fuzzy-match notice.

Two layers:

* Unit tests mock the database and pin the reordered-name step: full-text
  hits are kept only on a whole-word match with exactly one name, and the
  search reuses the caller's connection.
* Integration tests run the four MCP directory tools against a live PostgreSQL
  over TEMP tables, and are skipped when no database is reachable. They never
  read or write the real faculty/staff tables.

Run with:
    python -m pytest tests/test_name_order_search.py -v
"""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from api.services.name_matching import name_words
from tests.test_fuzzy_directory_search import _DB_KWARGS, _SKIP_REASON, _mock_db, _tool_fn

FUZZY_NOTICE_MARKER = "No exact match"


# ==============================================================================
# name_words
# ==============================================================================
class TestNameWords:

    @pytest.mark.parametrize("text,expected", [
        ("V Sunitha", ["v", "sunitha"]),
        ("Prof V Sunitha", ["v", "sunitha"]),
        ("Dr. V. Sunitha", ["v", "sunitha"]),
        ("Shashikumara A A", ["shashikumara", "a", "a"]),
        ("prof", []),
        ("", []),
    ])
    def test_lowercases_and_drops_punctuation_and_titles(self, text, expected):
        assert name_words(text) == expected


# ==============================================================================
# The reordered-name step in the detail lookups
# ==============================================================================
def _ft_hit(name):
    """One retrieve_faculty() result; only the name is read by the step."""
    return {"name": name}


class TestReorderedNameStep:

    def _lookup(self, query, hits):
        """Run get_faculty_details_db with the exact lookup missing and the
        full-text search returning `hits`; report the name selected, if any."""
        from api.services.faculty_service import get_faculty_details_db
        cursor = MagicMock()
        cursor.fetchone.side_effect = lambda: chosen[-1] if chosen else None
        chosen = []
        cursor.execute.side_effect = lambda sql, params=None: (
            chosen.append(("%s" % params[0],) + (None,) * 8) if "WHERE name = %s" in sql else None
        )
        cursor.fetchall.return_value = []
        with patch("api.services.faculty_service.db_connection", return_value=_mock_db(cursor)), \
             patch("api.services.faculty_service.PostgresFullTextRetriever") as ft, \
             patch("api.services.faculty_service.find_similar_names", return_value=[]):
            ft.return_value.retrieve_faculty.return_value = [_ft_hit(n) for n in hits]
            result = get_faculty_details_db(query)
        return chosen[0][0] if chosen else None, result, ft

    @pytest.mark.parametrize("query", ["V Sunitha", "Sunitha V", "Prof Sunitha", "Dr. V. Sunitha"])
    def test_whole_word_hit_is_selected_without_notice(self, query):
        name, result, _ = self._lookup(query, ["Sunitha v"])
        assert name == "Sunitha v"
        assert "No exact match" not in result

    @pytest.mark.parametrize("query,hits", [
        ("Sunitha Patel", ["Sunitha v"]),          # a query word the name lacks
        ("V Sunitha", ["Vasu Sunitha"]),           # 'v' only as a substring
        ("Yash", ["Yash vasavada", "Yash agrawal"]),  # ambiguous
        ("Prof", ["Sunitha v"]),                   # nothing left after titles
    ])
    def test_partial_substring_or_ambiguous_hits_are_not_selected(self, query, hits):
        name, _, _ = self._lookup(query, hits)
        assert name is None

    def test_search_runs_on_the_callers_cursor(self):
        _, _, ft = self._lookup("V Sunitha", ["Sunitha v"])
        assert ft.return_value.retrieve_faculty.call_args.kwargs["cursor"] is not None


def test_retriever_reuses_a_passed_cursor_and_opens_no_connection():
    from api.services.retrieval import PostgresFullTextRetriever
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    _mock_db(cursor)                                  # cursor.connection.cursor() -> cursor
    with patch("api.services.retrieval.db_connection") as pool:
        PostgresFullTextRetriever().retrieve_staff("A A Shashikumara", cursor=cursor)
    pool.assert_not_called()
    assert cursor.execute.call_args[0][1][0] == "Shashikumara"


# ==============================================================================
# Full-text token filter
# ==============================================================================
class TestRetrieverTokenFilter:

    @pytest.mark.parametrize("query", ["Prof V Sunitha", "Dr. V. Sunitha"])
    def test_titles_and_initials_are_dropped_from_the_tsquery(self, query):
        from api.services.retrieval import PostgresFullTextRetriever
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        with patch("api.services.retrieval.db_connection", return_value=_mock_db(cursor)):
            PostgresFullTextRetriever().retrieve_faculty(query)
        assert cursor.execute.call_args[0][1][0] == "Sunitha"

    def test_title_only_query_returns_nothing_without_sql(self):
        from api.services.retrieval import PostgresFullTextRetriever
        with patch("api.services.retrieval.db_connection") as mock_db:
            assert PostgresFullTextRetriever().retrieve_staff("Prof Dr") == []
        mock_db.assert_not_called()


# ==============================================================================
# search_staff delegates to the full-text path
# ==============================================================================
def test_search_staff_tool_uses_full_text_search():
    from dau_mcp.staff_mcp_server import search_staff
    with patch("api.services.staff_service.search_staff_db", return_value="RESULT") as fts:
        assert _tool_fn(search_staff)("A A Shashikumara") == "RESULT"
    fts.assert_called_once_with("A A Shashikumara")


# ==============================================================================
# The four MCP directory tools against a live PostgreSQL
# ==============================================================================
FACULTY_FIXTURE = ["Sunitha v", "Yash vasavada", "Yash agrawal", "Ankush chander", "Rahul muthu"]
STAFF_FIXTURE = ["Shashikumara A A", "Akash Desai"]

FACULTY_QUERIES = ["V Sunitha", "Sunitha V", "Prof Sunitha", "Prof V Sunitha", "Dr. V. Sunitha", "Sunitha"]
STAFF_QUERIES = ["A A Shashikumara", "A. A. Shashikumara", "Shashikumara A A", "Shashikumara"]


@pytest.mark.skipif(_DB_KWARGS is None, reason=str(_SKIP_REASON))
class TestDirectoryToolsAgainstLivePostgres:

    @pytest.fixture
    def patched_db(self):
        import psycopg2
        conn = psycopg2.connect(**_DB_KWARGS)
        with conn.cursor() as cur:
            # TEMP tables shadow the real ones for this session only.
            cur.execute("""
                CREATE TEMP TABLE faculty (
                    name VARCHAR(255), email VARCHAR(255), phone VARCHAR(100),
                    address TEXT, education TEXT, specialization TEXT,
                    profile_url TEXT, image_url TEXT,
                    faculty_type VARCHAR(50) DEFAULT 'Regular',
                    scraped_at TIMESTAMP DEFAULT now(),
                    search_vector tsvector GENERATED ALWAYS AS
                        (to_tsvector('english', coalesce(name, ''))) STORED
                ) ON COMMIT PRESERVE ROWS;
                CREATE TEMP TABLE staff (
                    name VARCHAR(255), email VARCHAR(255), phone VARCHAR(100),
                    address TEXT, qualification TEXT, designation VARCHAR(255),
                    profile_url TEXT, image_url TEXT,
                    scraped_at TIMESTAMP DEFAULT now(),
                    search_vector tsvector GENERATED ALWAYS AS
                        (to_tsvector('english', coalesce(name, ''))) STORED
                ) ON COMMIT PRESERVE ROWS;
            """)
            cur.executemany("INSERT INTO faculty(name) VALUES (%s);", [(n,) for n in FACULTY_FIXTURE])
            cur.executemany("INSERT INTO staff(name) VALUES (%s);", [(n,) for n in STAFF_FIXTURE])
        conn.commit()

        @contextmanager
        def fake_db_connection():
            yield conn
            conn.commit()

        modules = [
            "api.services.retrieval", "api.services.name_matching",
            "api.services.faculty_service", "api.services.staff_service",
            "dau_mcp.faculty_mcp_server", "dau_mcp.staff_mcp_server",
        ]
        patchers = [patch(f"{m}.db_connection", fake_db_connection) for m in modules]
        for p in patchers:
            p.start()
        try:
            yield conn
        finally:
            for p in reversed(patchers):
                p.stop()
            conn.close()

    @pytest.mark.parametrize("query", FACULTY_QUERIES)
    def test_search_faculty_finds_reordered_name(self, patched_db, query):
        from dau_mcp.faculty_mcp_server import search_faculty
        out = _tool_fn(search_faculty)(query)
        assert "Sunitha v" in out
        assert FUZZY_NOTICE_MARKER not in out

    @pytest.mark.parametrize("query", FACULTY_QUERIES)
    def test_get_faculty_details_resolves_without_fuzzy_notice(self, patched_db, query):
        from dau_mcp.faculty_mcp_server import get_faculty_details
        out = _tool_fn(get_faculty_details)(query)
        assert "Detailed Profile: Sunitha v" in out
        assert FUZZY_NOTICE_MARKER not in out

    @pytest.mark.parametrize("query", STAFF_QUERIES)
    def test_search_staff_finds_reordered_name(self, patched_db, query):
        from dau_mcp.staff_mcp_server import search_staff
        out = _tool_fn(search_staff)(query)
        assert "Shashikumara A A" in out
        assert FUZZY_NOTICE_MARKER not in out

    @pytest.mark.parametrize("query", STAFF_QUERIES)
    def test_get_staff_details_resolves_without_fuzzy_notice(self, patched_db, query):
        from dau_mcp.staff_mcp_server import get_staff_details
        out = _tool_fn(get_staff_details)(query)
        assert "Detailed Staff Profile: Shashikumara A A" in out
        assert FUZZY_NOTICE_MARKER not in out

    def test_service_details_lookup_resolves_reordered_name(self, patched_db):
        from api.services.faculty_service import get_faculty_details_db
        from api.services.staff_service import get_staff_details_db
        assert "Sunitha v" in get_faculty_details_db("V Sunitha")
        assert FUZZY_NOTICE_MARKER not in get_faculty_details_db("V Sunitha")
        assert "Shashikumara A A" in get_staff_details_db("A A Shashikumara")
        assert FUZZY_NOTICE_MARKER not in get_staff_details_db("A A Shashikumara")

    def test_misspelling_still_discloses_the_substitution(self, patched_db):
        from dau_mcp.faculty_mcp_server import get_faculty_details
        out = _tool_fn(get_faculty_details)("Chandar")
        assert "Ankush chander" in out
        assert FUZZY_NOTICE_MARKER in out

    @pytest.mark.parametrize("query", ["Sunitha Patel", "Rahul Machine"])
    def test_partial_name_is_never_presented_as_exact(self, patched_db, query):
        """Full-text search ranks 'Sunitha v' and 'Rahul muthu' first for these;
        a person missing a typed word must not come back as an exact match."""
        from dau_mcp.faculty_mcp_server import get_faculty_details
        out = _tool_fn(get_faculty_details)(query)
        assert "Detailed Profile" not in out or FUZZY_NOTICE_MARKER in out

    def test_detail_lookup_checks_out_one_connection(self, patched_db):
        from dau_mcp.faculty_mcp_server import get_faculty_details
        with patch("api.services.retrieval.db_connection") as pool:
            _tool_fn(get_faculty_details)("V Sunitha")
        pool.assert_not_called()
