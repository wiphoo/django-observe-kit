import time

import pytest

from observe_kit.otel.sql import scrub_sql


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT * FROM users WHERE email = 'jane@x.com'", "SELECT * FROM users WHERE email = ?"),
        (
            "SELECT col1 FROM t2 WHERE a = 5 AND b = 1.5e3",
            "SELECT col1 FROM t2 WHERE a = ? AND b = ?",
        ),
        (
            'SELECT "user"."id" FROM "user" WHERE "user"."id" = %s',
            'SELECT "user"."id" FROM "user" WHERE "user"."id" = %s',
        ),
        ("SELECT $1, %(name)s", "SELECT $1, %(name)s"),
        ("SELECT 'it''s secret'", "SELECT ?"),
        (r"SELECT E'a\'secret'", "SELECT ?"),
        ("SELECT $$secret$$, $tag$ a $$ secret $tag$", "SELECT ?, ?"),
        ("SELECT 0xDEADBEEF, X'1F'", "SELECT ?, X?"),
        ("SELECT 1 -- jane@x.com", "SELECT ?  "),
        ("SELECT /* jane@x.com */ 1", "SELECT   ?"),
        ("SELECT 'unterminated secret", "SELECT ?"),
        ("SELECT /* unterminated secret", "SELECT  "),
        # A nested comment runs to the end of the statement.
        ("SELECT /* a /* b */ hidden */ 1", "SELECT  "),
        # Where this string ends depends on standard_conforming_strings.
        (r"SELECT 'a\'hidden', 'two'", "SELECT ?"),
        (r"SELECT 'it''s\'hidden', 'two'", "SELECT ?"),
        (r"SELECT 'a\\b', 'c'", "SELECT ?, ?"),
    ],
)
def test_scrub_sql(sql: str, expected: str) -> None:
    assert scrub_sql(sql) == expected


def test_non_ascii_dollar_tag_is_scrubbed() -> None:
    assert scrub_sql("SELECT $ä$ jane@x.com $ä$, $aö1$ b $aö1$") == "SELECT ?, ?"


def test_unterminated_identifier_is_hidden() -> None:
    assert scrub_sql("SELECT \"unterminated, 'secret'") == "SELECT ?"


def test_unclosed_parameters_scrub_in_linear_time() -> None:
    start = time.perf_counter()
    scrub_sql("%(" * 100_000)
    assert time.perf_counter() - start < 2


def test_long_non_ascii_tag_scrubs_in_linear_time() -> None:
    start = time.perf_counter()
    scrub_sql("$" + "ä" * 10_000)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    "sql,expected",
    [
        ('SELECT "a \'secret\' ""', "SELECT ?"),
        ('SELECT "a""b", "c""" FROM t', 'SELECT "a""b", "c""" FROM t'),
    ],
)
def test_identifier_with_doubled_quotes(sql: str, expected: str) -> None:
    assert scrub_sql(sql) == expected


def test_long_statement_is_cut() -> None:
    out = scrub_sql("INSERT INTO t VALUES " + "(1)," * 5000)
    assert len(out) == 2000 and out.endswith("...")


def test_very_long_statement_scrubs_quickly() -> None:
    sql = "INSERT INTO t VALUES " + "(1, 'a')," * 500_000
    start = time.perf_counter()
    out = scrub_sql(sql)
    assert time.perf_counter() - start < 0.5
    assert len(out) == 2000 and out.endswith("...")


def test_literal_across_the_input_limit_is_hidden() -> None:
    # The comment scrubs to one space, so the output is far below 2000 characters.
    head = "SELECT /*" + "c" * 19_975 + "*/ '"
    assert len(head) < 20_000 < len(head) + 30
    assert scrub_sql(head + "jane" * 20 + "' FROM t") == "SELECT   ?..."
